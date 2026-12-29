"""Child Mind spawning — sequential MVP.

A child Mind is a fresh ``ScigentAgent`` with:
- parent_session_id set (lineage)
- restricted tool list (allowlist by name)
- restricted iteration budget (default 64, clamped to the operator-owned [8, 120] range)
- bg_review disabled (parent owns finding rollup)
- system_prompt_extras carrying the sub-task brief

The parent calls ``delegate_task(task_brief, tool_allowlist, max_iters)`` and
gets back a structured ``{child_session_id, text, tool_calls, iterations_used}``.
The child's State DB rows are linked via parent_session_id
so the reasoning cache can reconstruct the lineage.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from scigent.agents.capability_policy import HOST_ONLY_TOOL_NAMES
from scigent.bio_tools.wrap import bio_tool
from scigent.delegation import depth as _depth
from scigent.delegation import stop_registry
from scigent.delegation.child_contract import ChildContract, child_contract_schema
from scigent.delegation.query import (
    EvidenceCursorError,
    build_artifact_manifest,
    classify_exit,
    is_stopped_exit_reason,
    page_artifact_evidence,
    page_tool_evidence,
    page_transcript_evidence,
    partial_result_descriptor,
)
from scigent.delegation.stop_registry import stop_fenced_emitter as _stop_fenced_emitter
from scigent.inflight_runs import SessionRunBusyError, claim_session_run
from scigent.reasoning.delegation_sink import (
    clear_delegation_sink,
    current_delegation_sink,
    emit_delegation,
    set_delegation_sink,
)

if TYPE_CHECKING:  # type-only — avoid the agents/config/kernel import cycle at runtime
    from scigent.agents.registry import AgentManifest
    from scigent.config import ScigentConfig
    from scigent.kernel.agent import ToolSpec
    from scigent.profile import LocalProfile

logger = logging.getLogger(__name__)


# SOFT-2844 (D2): the envelope's ``ok`` is ``classify_exit(...).delivered_ok`` — the MERIT facet of the
# single delegation-exit classifier (scigent/delegation/query.py). There is no longer a second local
# success function to drift from ``terminal_status`` (the glyph facet); both derive from one verdict.


# SOFT-2707 (WU-B+D): fail-open counter for completion-review infra failures. A reviewer-side error
# (transport, DB, parse) must NEVER break a delegation — we log, bump this, and return the ORIGINAL
# result. Bumped in ``_run_completion_review``'s except; readable by tests + a future doctor check.
_completion_review_degrade_count = 0

# SOFT-3331: the background rail owns these lifecycle literals. StateDB accepts the values
# through conditional methods but does not source a competing delegation vocabulary.
_LATE_RETURN_PENDING_STATUS = "awaiting_late_return"
_INTERRUPTED_DELIVERY_ERROR = "child_interrupted"


def _completion_review_degrade_reset_for_tests() -> None:
    global _completion_review_degrade_count
    _completion_review_degrade_count = 0


# Recursion guard — prevents accidental infinite delegate_task chains. This is the DEFAULT
# depth cap; the LIVE cap ``delegate_task`` enforces is ``ScigentConfig.max_delegation_depth``
# (which defaults to this value, d7.C/SOFT-1361). Retained as the module default and the redteam
# pin's reference — the redteam suite asserts the refused ``depth_cap`` equals this constant, so
# the config default and ``_DEPTH_CAP`` must stay equal (both 3 ↔ the byte-stable "depth 3" hint).
_DEPTH_CAP = 3
# SOFT-2792: FLOOR of the delegated-child iteration clamp in ``_run_one_brief``. The CEILING is
# operator-owned config (``ScigentConfig.max_delegate_iterations``); only the floor is a module
# constant, because a floor is not an authority grant — it just refuses to spawn a child too small
# to finish anything. Same duplication-plus-pin shape as ``_DEPTH_CAP`` above: the config
# validator's lower bound is this number, and tests/test_delegation_stamp.py pins that they agree.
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

# obs0.5 (SOFT-1715): the activity emitter rides the SAME copy_context hop as _parent_ctx_var /
# cancel_event — a ContextVar holding the emitter *by reference*, so the one snapshot that carries
# parent-ctx + depth to a delegated child (to_thread on the worker path, copy_context() on the
# background/fan-out paths) also carries the enclosing turn's emitter. The value is
# ``ActivityEmitter | None``; ``current_activity_emitter`` collapses the unset case to NOOP_EMITTER
# so a child with no enclosing turn still gets a live (no-op) sink. Typed as Any-ish here to keep
# this leaf declaration import-cycle-free (the concrete type lives in scigent.kernel.activity, imported
# locally in the accessors below — see the from-scigent.kernel local-import idiom used across this pkg).
_activity_var: contextvars.ContextVar[Any] = contextvars.ContextVar("scigent_activity_emitter", default=None)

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

    Deliberately NOT the ad-hoc path's other two exclusions: ``META_TOOL_NAMES`` and ``ALL_BUILTINS``
    are stripped there because that path INHERITS the parent's ToolSpec objects, whose ``func``
    closures are bound to the parent's manifest and artifact dir. A persona-scoped child resolves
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


# SOFT-2400 (Task 7): the ad-hoc delegated child's ratified kernel-capability profile — a SINGLE
# constant consumed by both ``_adhoc_child_manifest`` (which stamps it onto the child's synthetic
# manifest) and ``_resolve_child_scope``'s emptiness-check (which must know which builtins that
# profile actually grants, not merely which builtins exist). Previously this was a bare "analyst"
# literal at each site, correct only by coincidence of the two never drifting apart; naming it once
# and importing ``profile_builtins`` at the guard turns that coincidence into an enforced invariant —
# if this constant is ever repointed at a narrower profile, both sites move together automatically,
# and an unknown profile name raises (``profile_builtins``'s closed-taxonomy ``ValueError``) rather
# than silently granting nothing.
_ADHOC_CHILD_PROFILE = "analyst"


# SOFT-2871: the process-wide FAN-OUT semaphore (h4/SOFT-1514, `max_inflight_delegates`) is GONE.
# `delegate_parallel` no longer runs its own thread pool — every brief is launched on the same
# per-session background rail `delegate_task` uses, so there is exactly ONE delegation concurrency
# pool per session and a fan-out wider than it QUEUES instead of drawing from a second, differently
# sized, process-wide budget. See `_bg_sems` below.
def _reset_inflight_semaphore_for_tests() -> None:
    """Deprecated shim (SOFT-2871): resets the per-session BACKGROUND pools instead.

    Kept because a dozen delegation test modules call it in their isolation fixtures and the intent
    they express — "clear whatever delegation-concurrency state leaked from the last test" — is still
    exactly right; only the pool it names has been retired. Forwarding rather than deleting keeps
    those fixtures honest instead of silently isolating nothing.
    """
    _reset_background_semaphore_for_tests()


# h8 (SOFT-1514) / SOFT-2871: ALL process state for background-delegation admission, capacity, and
# cooperative cancel lives behind ONE object and ONE lock. It replaces what were four per-session maps
# + a live-children registry + a process-wide ceiling, each with its own lock and hand-rolled counter
# bookkeeping — a surface whose delicacy produced a deadlock (the reclaim-by-probe) and a dual-pool
# cap-bypass (the get-then-reserve gap) during review. Collapsing them makes "admit", "take a slot",
# "reclaim", and "cancel the tree" methods on one lock rather than cross-cutting comment-enforced
# ordering.

#: SOFT-2871: how many launches may WAIT for a slot per session, on top of the ones running. The pool
#: went from refuse-when-full to queue-when-full so a fan-out wider than the cap still launches every
#: brief; this bound is what keeps "queue" from meaning "unbounded". Module-level so tests can shrink it.
_BG_MAX_QUEUED_PER_SESSION = 16

#: SOFT-2844 (D3): how much longer the outer reap waits than the child's own in-kernel deadline, so the
#: two can never race. Small and fixed: it only has to cover the child noticing its deadline at the next
#: loop head and unwinding, not any real work.
_BG_JOIN_GRACE_S = 30.0


class _BackgroundChildPool:
    """Admission, capacity, and cancel state for background delegations — one lock over everything.

    Capacity model (SOFT-2844 D4 + SOFT-2871): a PER-SESSION pool (fair unit — one host's fan-out can't
    starve another session in the same process) nested UNDER a process-wide ceiling (box
    safety — total running children never exceeds ``max_total_background_delegates``). Over the
    per-session cap, launches QUEUE (bounded) rather than refuse. Every counter mutation is under
    ``_lock``; the two BLOCKING waits — a session slot and the global slot — happen on the child's own
    thread OUTSIDE the lock, so the lock only ever guards fast dict work.

    Two invariants the flat version kept getting wrong, now structural:
    * ``admit`` reserves the queue seat AND resolves the pool under ONE lock hold, so a launch is
      counted before the pool can be reclaimed (no get-then-reserve gap → no dual pool).
    * ``release_slot`` reclaims a session's pool only when it has ZERO held AND ZERO queued, decided
      under the same lock that hands both out (no probe → no stranded waiter / deadlock).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sems: dict[str, threading.BoundedSemaphore] = {}  # per-session slot pool
        self._active: dict[str, int] = {}  # slots currently HELD, per session
        self._queued: dict[str, int] = {}  # launches currently WAITING for a slot, per session
        self._cancels: dict[str, set[threading.Event]] = {}  # live children's cancel Events, per session
        self._global: threading.BoundedSemaphore | None = None  # process-wide ceiling (never discarded)

    # --- admission (host thread) ------------------------------------------------------------------
    def admit(self, session_id: str, per_session_cap: int) -> threading.BoundedSemaphore | None:
        """Reserve a queue seat and return this session's pool, atomically; None if the queue is full."""
        with self._lock:
            if self._queued.get(session_id, 0) >= _BG_MAX_QUEUED_PER_SESSION:
                return None
            sem = self._sems.get(session_id)
            if sem is None:
                sem = threading.BoundedSemaphore(per_session_cap)
                self._sems[session_id] = sem
            self._queued[session_id] = self._queued.get(session_id, 0) + 1
            return sem

    def global_ceiling(self, total_cap: int) -> threading.BoundedSemaphore:
        """The process-wide ceiling semaphore, created on first use. Resolved on the host thread;
        ACQUIRED on the child thread (after its session slot — consistent session→global order, so the
        two blocking waits can never deadlock)."""
        with self._lock:
            if self._global is None:
                self._global = threading.BoundedSemaphore(total_cap)
            return self._global

    # --- slot lifecycle (child thread) ------------------------------------------------------------
    def note_slot_acquired(self, session_id: str) -> None:
        with self._lock:
            self._active[session_id] = self._active.get(session_id, 0) + 1

    def release_queue_seat(self, session_id: str) -> None:
        with self._lock:
            self._decrement(self._queued, session_id)

    def release_slot(self, session_id: str, sem: threading.BoundedSemaphore) -> None:
        """Give a session slot back and reclaim the pool once it has zero held AND zero queued."""
        with self._lock:
            sem.release()
            self._decrement(self._active, session_id)
            if not self._active.get(session_id) and not self._queued.get(session_id):
                self._sems.pop(session_id, None)  # fully idle → reclaim, no waiter to strand

    @staticmethod
    def _decrement(counter: dict[str, int], key: str) -> None:
        remaining = counter.get(key, 1) - 1
        if remaining > 0:
            counter[key] = remaining
        else:
            counter.pop(key, None)

    # --- cooperative cancel registry (SOFT-2844 D1) ------------------------------------------------
    def register_child(self, session_id: str, cancel: threading.Event) -> None:
        with self._lock:
            self._cancels.setdefault(session_id, set()).add(cancel)

    def unregister_child(self, session_id: str, cancel: threading.Event) -> None:
        with self._lock:
            live = self._cancels.get(session_id)
            if live is None:
                return
            live.discard(cancel)
            if not live:
                self._cancels.pop(session_id, None)

    def child_events(self, session_id: str) -> list[threading.Event]:
        """Snapshot this session's live children's cancel Events (SOFT-3152).

        The only handle a caller outside this class has on "who are this host's live children"; the
        stop registry turns them back into session ids (``sessions_for_events``), which is what a
        real teardown needs. A snapshot, so callers never iterate under the pool lock.
        """
        with self._lock:
            return list(self._cancels.get(session_id, ()))

    def cancel_children(self, session_id: str) -> int:
        """Stop every live child; return how many were signalled. Snapshot under the lock, deliver
        outside it (signalling an already-finished child is a harmless no-op nobody reads)."""
        events = self.child_events(session_id)
        for ev in events:
            try:
                # SOFT-3152: through the registry's one stop door, so this fan-out also latches each
                # child's `_interrupt_requested`. Setting the Event alone left a child mid tool-batch
                # sitting through the rest of it — the batch break reads the FLAG, the loop head reads
                # the Event, and only the loop head was ever reached.
                stop_registry.signal_stop(ev)
            except Exception:  # noqa: BLE001 — one bad Event must not strand the rest
                logger.debug("background-child cancel failed", exc_info=True)
        return len(events)

    def reset_for_tests(self) -> None:
        """Drop ALL background-delegation state so the next launch starts clean (test isolation)."""
        with self._lock:
            self._sems.clear()
            self._active.clear()
            self._queued.clear()
            self._cancels.clear()
            self._global = None


#: The one process-wide instance. External callers use the thin module functions below.
_BG_POOL = _BackgroundChildPool()


def cancel_background_children(parent_session_id: str) -> int:
    """Cooperatively cancel every live background child of ``parent_session_id``; return how many.

    The EXPLICIT half of SOFT-2844 (D1) — the public seam ``ScigentAgent.interrupt(cancel_children=True)``
    calls. Children stop at their kernel loop head (``_delegation_stop`` reads the Event and returns
    ``"cancelled"``), so this is cooperative, not a kill — an in-flight opaque worker call still runs to
    completion, the same accepted gap as SOFT-1368. Best-effort and total: never raises.
    """
    return _BG_POOL.cancel_children(parent_session_id)


def _reset_background_semaphore_for_tests() -> None:
    """Drop ALL background-delegation state (pools, counters, cancel registry, global ceiling) so the
    next launch starts clean. The one reset both the autouse fixture and the ``_reset_inflight`` /
    ``_reset_live_bg_children`` shims below call, so no isolation path can forget a piece of state."""
    _BG_POOL.reset_for_tests()


def _reset_live_bg_children_for_tests() -> None:
    """Back-compat shim (SOFT-2871): the live-children registry is now part of the pool, so a full
    reset covers it. Kept because some test fixtures call it by name."""
    _BG_POOL.reset_for_tests()


def _current_depth() -> int:
    return _depth_var.get()


def _enter() -> int:
    d = _current_depth() + 1
    _depth_var.set(d)
    return d


def _exit() -> None:
    _depth_var.set(max(0, _current_depth() - 1))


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


def _resolve_parent_context() -> dict[str, Any] | None:
    """Pull parent-session context out of the ContextVar stash, if any.

    The kernel publishes parent context (``set_parent_context``) before a direct tool dispatch
    AND before invoking the worker; ``delegate_task`` reads it to wire the child's lineage +
    inheritable tools.
    """
    return _parent_ctx_var.get()


def _autonomy_refusal(parent_ctx: Mapping[str, Any]) -> dict[str, Any] | None:
    """Q5 / throttling plan §C: autonomy mode 0 (step-by-step) allows NO children at all.

    Checked by every spawn entry point (``delegate_task``, ``delegate_parallel``, ``resume_delegation``)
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
    """``(depth, refusal)`` for a spawn by the parent session: the ONE rule
    ``code_dev.workspace.depth.may_delegate`` (mode 0 has no children at all, Q5; then the depth cap,
    X3), fed the depth from ``delegation.depth.session_depth`` (stored at creation + lineage + this
    Context's runtime copy) and the mode from ``runtime.autonomy.effective_mode``.

    The refusal payloads keep their wording homes: ``runtime.autonomy`` for the mode,
    ``delegation.depth`` for the depth cap."""
    from scigent.code_dev.interfaces import STEP_MODE_NO_CHILDREN
    from scigent.code_dev.workspace.depth import may_delegate

    session_id = str(parent_ctx["parent_session_id"])
    depth = _delegation_depth(parent_ctx)
    try:
        refusal = may_delegate({"session_id": session_id}, config, _autonomy_mode(session_id), observed_depth=depth)
    except ValueError:  # an invalid configured cap: the delegation layer's own reading decides
        logger.warning("may_delegate rejected the configuration; using the delegation depth cap", exc_info=True)
        return depth, _depth.depth_refusal(depth, config)
    if refusal is None:
        return depth, None
    if refusal.code == STEP_MODE_NO_CHILDREN:
        return depth, _autonomy_refusal(parent_ctx) or {"ok": False, "error": "autonomy_mode_forbids_delegation"}
    return depth, _depth.depth_refusal(depth, config) or {
        "ok": False,
        "error": "recursion_cap_exceeded",
        "depth": depth,
        **{k: v for k, v in dict(refusal.detail).items() if k != "limit"},
    }


# -- the child's fixed active directory and contract (owner decisions Q2, Q4) ---------------------
#
# A child's active directory is fixed at spawn: the parent's (default), a descendant of it, or another
# folder inside the parent's own reach (``permissions.access``). Its ``ChildContract`` can only narrow
# the reach it inherits. Code-dev persona children run on the fan-out substrate only (Q4).

#: Model-facing wording for the delegation tools' ``active_dir`` / ``contract`` refusals: its one home.
_ACTIVE_DIR_HINTS: dict[str, str] = {
    "invalid_contract": (
        'contract must be {access: [{path, access: "read" | "read_write"}]}; relative paths need an '
        "active directory."
    ),
    "OUTSIDE_PARENT_SCOPE": (
        "a child starts in your current directory or below it, or inside a folder you already hold "
        "access to; pick a directory there."
    ),
    "INVALID_PATH": "active_dir must name an existing directory, relative to your current directory or absolute.",
    "code_dev_requires_fanout": (
        "delegation from a code session runs only on the fan-out runtime, which is unavailable for this "
        "child; do the sub-task yourself."
    ),
}


def _code_dev_refusal(error: str, **detail: Any) -> dict[str, Any]:
    return {"ok": False, "error": error, **detail, "hint": _ACTIVE_DIR_HINTS[error]}


def _parent_dir_view(parent_session_id: str) -> Any | None:
    """The parent's ``code_dev.session_dir`` view (current dir + privileges), or ``None`` for a
    non-code session. A failing resolve reads as ``None`` (logged)."""
    if not parent_session_id:
        return None
    try:
        from scigent.code_dev import session_dir

        return session_dir.resolve(parent_session_id)
    except Exception:  # noqa: BLE001
        logger.warning("code-dev: session directory lookup failed for %s", parent_session_id, exc_info=True)
        return None


def _parent_reaches(parent_session_id: str, logical: str) -> bool:
    """Whether the parent's own reach (scratchpad, active directory, access contracts) covers ``logical``."""
    from scigent.permissions import access

    try:
        return access.resolver().may_read(parent_session_id, logical)
    except Exception:  # noqa: BLE001 - an unreadable reach grants nothing
        logger.warning("delegation: reach lookup failed for %s", parent_session_id, exc_info=True)
        return False


def _child_active_dir(parent_ctx: Mapping[str, Any], requested: Any) -> tuple[Any, Any, dict[str, Any] | None]:
    """``(child_dir, parent_dir, refusal)`` for one brief: the parent's active directory by default, or
    ``requested`` (relative to it, or absolute) when it is a descendant or inside the parent's reach.

    The parent's directory comes from its session row (``session_dir.resolve``), else the directory
    bound for this tool call (``workspace.context``). Resolved synchronously, so a bad ``active_dir``
    is refused before anything is minted."""
    from scigent.code_dev.interfaces import INVALID_PATH, OUTSIDE_PARENT_SCOPE, ActiveDir
    from scigent.code_dev.workspace.active_dir import make_active_dir, resolve_path, validate_child_dir
    from scigent.code_dev.workspace.context import active_dir_or_none

    parent_sid = str(parent_ctx.get("parent_session_id") or "")
    view = _parent_dir_view(parent_sid)
    parent_dir = view.active_dir if view is not None else active_dir_or_none()
    raw = requested.strip() if isinstance(requested, str) else requested
    if raw is not None and not isinstance(raw, (str, os.PathLike)):
        return None, parent_dir, _code_dev_refusal(INVALID_PATH, reason="not_a_string")
    if not raw:
        return parent_dir, parent_dir, None
    out = None
    if parent_dir is not None:
        out = validate_child_dir(parent_dir, raw)
        if isinstance(out, ActiveDir):
            return out, parent_dir, None
        res = resolve_path(parent_dir, raw)
        cand = res.as_active_dir() if out.code == OUTSIDE_PARENT_SCOPE and res.ok else None
    else:
        try:
            cand = make_active_dir(raw)
        except ValueError:
            return None, None, _code_dev_refusal(INVALID_PATH, reason="not_absolute", path=str(raw))
    if cand is not None and _parent_reaches(parent_sid, cand.logical):
        # Q2: beyond the parent's directory, only as far as the parent's own reach.
        if os.path.isdir(cand.real):
            return cand, parent_dir, None
        return None, parent_dir, _code_dev_refusal(INVALID_PATH, reason="not_a_directory", path=cand.logical)
    if out is None:
        return None, None, _code_dev_refusal(OUTSIDE_PARENT_SCOPE, path=cand.logical)
    detail = {k: v for k, v in dict(out.detail).items() if k in {"reason", "path", "parent"}}
    error = out.code if out.code in _ACTIVE_DIR_HINTS else INVALID_PATH
    return None, parent_dir, _code_dev_refusal(error, **detail)


def _child_contract(raw: Any, child_dir: Any) -> tuple[ChildContract | None, dict[str, Any] | None]:
    """``(contract, refusal)`` for one brief's ``contract`` argument; relative paths join the child's directory."""
    try:
        contract = ChildContract.parse(raw, base=child_dir.logical if child_dir is not None else None)
    except ValueError as exc:
        return None, _code_dev_refusal("invalid_contract", reason=str(exc))
    return (contract if contract.access else None), None


def _is_code_dev_child(scope: Mapping[str, Any]) -> bool:
    """Whether the child runs a code-dev persona (Q4: fan-out substrate only)."""
    from scigent.code_dev.integration import is_code_dev_manifest

    return is_code_dev_manifest(scope.get("child_manifest"))


def _brief_scope(brief: Mapping[str, Any], *, parent_ctx: Mapping[str, Any], config: Any) -> dict[str, Any]:
    """One brief's child scope (persona / allowlist, the child's fixed directory and contract), or
    ``{"error": payload}``. Synchronous: a malformed brief is refused before anything is minted."""
    child_dir, parent_dir, refused = _child_active_dir(parent_ctx, brief.get("active_dir"))
    if refused is not None:
        return {"error": refused}
    contract, refused = _child_contract(brief.get("contract"), child_dir)
    if refused is not None:
        return {"error": refused}
    scope = _resolve_child_scope(
        persona=str(brief.get("persona", "")),
        tool_allowlist=str(brief.get("tool_allowlist", "")),
        parent_tools=parent_ctx["parent_tools"],
        parent_declared_tool_scope=parent_ctx.get("parent_declared_tool_scope"),
        config=config,
    )
    if "error" in scope:
        return scope
    return {
        **scope,
        "child_active_dir": child_dir,
        "parent_active_dir": parent_dir,
        "child_contract": contract,
        "code_dev_child": _is_code_dev_child(scope),
    }


def _code_dev_route_refusal(scope: Mapping[str, Any], route: Any) -> dict[str, Any] | None:
    """Q4: a code-dev child never takes the legacy rail. ``None`` unless ``scope`` is a code-dev
    child's and ``route`` is not the fan-out."""
    if not scope.get("code_dev_child") or route.route == "fanout":
        return None
    return _code_dev_refusal("code_dev_requires_fanout", rule=route.rule)


def _child_dir_brief_line(scope: Mapping[str, Any], child_agent_id: str) -> str | None:
    """The child's directory line for its brief, rendered by the line's one authored home
    (``workspace.turn_context``); ``None`` for a child without one."""
    child_dir = scope.get("child_active_dir")
    if child_dir is None:
        return None
    from scigent.code_dev.workspace.turn_context import active_dir_turn_lines

    row = {"active_agent_id": child_agent_id, "active_dir": child_dir.logical}
    lines = active_dir_turn_lines(row, parent=scope.get("parent_active_dir"), is_code=lambda _a: True, is_dir=None)
    return "\n".join(lines) or None


def _persist_child_active_dir(db: Any, child_session_id: str, child_dir: Any) -> None:
    """Store the child's directory on its row right after the mint. Raises when the directory cannot be
    stored on a DB that supports it: a child must never run in a directory its row does not record."""
    set_dir = getattr(db, "set_session_active_dir", None)
    if not callable(set_dir):
        logger.debug("state DB has no active-dir column yet; child %s keeps its in-process binding", child_session_id)
    else:
        set_dir(child_session_id, child_dir.logical)
    try:
        from scigent.code_dev import session_dir

        session_dir.default_session_directory().invalidate(child_session_id)
    except Exception:  # noqa: BLE001
        logger.debug("session directory invalidate failed for %s", child_session_id, exc_info=True)


def _bind_child_reach(db: Any, child_session_id: str, child_dir: Any, contract: ChildContract | None) -> None:
    """Fix the minted child's directory and contract before it runs; raises when either cannot be stored."""
    if child_dir is not None:
        _persist_child_active_dir(db, child_session_id, child_dir)
    if contract is not None:
        contract.apply(child_session_id)


def _child_bind_kwargs(scope: Mapping[str, Any]) -> dict[str, Any]:
    """The legacy-rail launch kwargs carrying a child's fixed directory and contract (only those set)."""
    pairs = (("child_dir", scope.get("child_active_dir")), ("contract", scope.get("child_contract")))
    return {k: v for k, v in pairs if v is not None}


def set_parent_context(
    *,
    parent_session_id: str,
    parent_tools: list[Any],
    parent_declared_tool_scope: list[str] | None = None,
    cancel_event: Any = None,
    gateway: Any = None,
    parent_unattended: bool = False,
) -> None:
    """Publish parent context for delegation. Set kernel-side before a direct tool dispatch
    (``_invoke_tool``) and before invoking the worker (``_call_llm``) so a ``delegate_task`` call on
    either path resolves the parent's session + tools.

    ``parent_declared_tool_scope`` is the delegating manifest's raw ``tool_scope``. A copy is carried
    so ad-hoc inheritance can distinguish declared grants from parent-local direct registrations;
    manifest-less/manual callers may omit it.

    ``cancel_event`` (h6, SOFT-1514) is the host's ``threading.Event`` cooperative-cancel signal; a
    child reads it (shared by reference across ``copy_context``) and stops at its loop head when set.

    ``gateway`` (SOFT-2464) is the parent agent's owning gateway (opaque ``Any`` — this module never
    imports the gateway type, keeping delegation import-cycle-free). Carried so ``_run_one_brief``
    can retain a finished delegate in the gateway LRU, preserving its ephemeral runtime state across
    a background wake. ``None`` off a gateway (unit tests / non-gateway callers) → retention skipped.

    ``parent_unattended`` (SOFT-2707 WU-F) is the DELEGATING parent turn's
    ``_turn_unattended`` at delegate-time. It is the correct signal for the completion-review
    escalation gate: a delegate CHILD's own ``_turn_unattended`` is always False (its
    ``run_conversation(origin="composed")`` folds busy messages), and attendedness is per-agent,
    never inherited — so the child cannot tell whether a human is watching the enclosing turn.
    Threading the parent's flag here lets ``_run_completion_review`` escalate revisions-exhausted
    ONLY when no human saw the run.

    Optional + keyword-only → back-compat with existing 2-arg callers/tests."""
    _parent_ctx_var.set(
        {
            "parent_session_id": parent_session_id,
            "parent_tools": parent_tools,
            "parent_declared_tool_scope": (
                list(parent_declared_tool_scope) if parent_declared_tool_scope is not None else None
            ),
            "cancel_event": cancel_event,
            "gateway": gateway,
            "parent_unattended": parent_unattended,
        }
    )


def clear_parent_context() -> None:
    _parent_ctx_var.set(None)


def set_activity_emitter(emitter: Any) -> None:
    """Publish the activity emitter for delegation (obs0.5, SOFT-1715). Set at the
    same kernel sites that call set_parent_context so one copy_context snapshot
    carries both to a delegated child by reference. ``emitter`` is an
    ``scigent.kernel.activity.ActivityEmitter`` (typed loosely here — the import is
    kept local, see _activity_var, to preserve the delegation pkg's runtime
    cycle-avoidance discipline)."""
    _activity_var.set(emitter)


def current_activity_emitter() -> Any:
    """Resolve the emitter carried across the delegation hop; NOOP_EMITTER when a
    child has no enclosing turn (unset ContextVar) — best-effort, never raises.
    Returns an ``scigent.kernel.activity.ActivityEmitter`` (NOOP_EMITTER imported
    locally to keep this leaf accessor import-cycle-free)."""
    # Local import (not top-level): activity itself is a stdlib-only leaf, but reaching it drags in
    # scigent.kernel.__init__ -> agent.py (heavy) at import time. The delegation pkg deliberately keeps
    # kernel imports lazy (see the TYPE_CHECKING note at top + the set_parent_context call sites) so
    # `import scigent.delegation.spawn` stays light and cycle-free — same local-import idiom used across
    # this module. obs0.5 / SOFT-1715.
    from scigent.kernel.activity import NOOP_EMITTER

    emitter = _activity_var.get()
    return emitter if emitter is not None else NOOP_EMITTER


# obs3 (SOFT-1708): a delegated child's trace linkage rides the SAME copy_context hop as
# _activity_var / _parent_ctx_var. Carries (trace_id, parent_span_id) so a child nests its
# spans under the parent's trace — the child inherits the trace_id and its LLM spans parent
# under parent_span_id (the delegate_task tool call on the direct-dispatch path, or the
# enclosing worker LLM call best-effort on the worker path). Unset → ("", None): the child
# mints its own trace root (pre-obs3 behavior), e.g. when muted or spawned outside a turn.
_trace_ctx_var: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "scigent_delegation_trace_ctx", default=None
)


def set_trace_context(*, trace_id: str, parent_span_id: str | None) -> None:
    """Publish the parent's trace linkage for delegation (obs3, SOFT-1708). Set at the same
    kernel sites that call set_parent_context / set_activity_emitter so one copy_context
    snapshot carries it to a delegated child, which reads it via current_trace_context at
    construction.

    ``parent_span_id`` is the parent's ``delegate_task`` tool-call id (direct-dispatch path) or the
    enclosing worker LLM call (worker path, best-effort). It is the backend-neutral signal the child's
    telemetry sinks resolve cross-sink to nest the child agent span under ``delegate_task`` (SOFT-2095)
    — no per-backend context is carried here."""
    _trace_ctx_var.set({"trace_id": trace_id, "parent_span_id": parent_span_id})


def current_trace_context() -> tuple[str, str | None]:
    """Resolve the parent trace linkage carried across the delegation hop; ("", None) when a
    child has no enclosing turn (unset ContextVar) — best-effort, never raises. The child then
    mints its own trace root (pre-obs3 behavior)."""
    ctx = _trace_ctx_var.get()
    if not ctx:
        return "", None
    return ctx.get("trace_id", "") or "", ctx.get("parent_span_id")


# obs (SOFT-2095, F3): a one-shot close for the host's `delegate_task` telemetry span on the
# BACKGROUND path. Host delegation is async-by-default — `delegate_task` dispatches a detached child
# and returns in ~ms, so if the kernel closed its tool span inline the span would be gone before the
# child opens its agent span, and the child's cross-sink parent lookup (`_find_open_span`) would miss
# → the child orphans into a second root. The kernel instead publishes this closer (closing over the
# host's telemetry instrument + the tool span's call_id) BEFORE dispatch and skips the inline close, so
# the span stays OPEN across the hop; the child then fires it the moment ITS agent span has latched the
# parent (kernel `run_conversation`), giving the span a ~dispatch duration rather than the child's whole
# run. `_spawn_background_child`'s finally is an idempotent fallback (one-shot) for a child that never
# emits an agent span. ``None`` when telemetry is off / not a delegation.
_span_closer_var: contextvars.ContextVar[Callable[[], None] | None] = contextvars.ContextVar(
    "scigent_delegation_span_closer", default=None
)


def set_delegation_span_closer(closer: Callable[[], None] | None) -> None:
    """Publish (or clear, with ``None``) the one-shot `delegate_task` span-closer for the background
    path (obs SOFT-2095/F3). Set kernel-side right before dispatching the tool; read once by
    ``_spawn_background_child`` at dispatch, threaded to the child, and fired (zero-arg) when the child's
    agent span latches — or from the bg-thread finally as a fallback."""
    _span_closer_var.set(closer)


def current_delegation_span_closer() -> Callable[[], None] | None:
    """The one-shot span-closer carried to a background delegation, or ``None``. Best-effort."""
    return _span_closer_var.get()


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
    same worker turn isn't poisoned. Applied UNDER ``@bio_tool`` — ``functools.wraps`` preserves the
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


@bio_tool()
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
        immediately. ``launch_campaign`` (``scigent/schedulers/api.py``) passes ``background=False``.
    active_dir
        The child's fixed active directory, resolved against the parent's; empty inherits it. Bounded
        by the parent's reach and refused synchronously otherwise (:func:`_child_active_dir`).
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
    # Local import avoids a circular import (delegation -> agent -> tools -> delegation).
    # Loaded BEFORE the depth check so the cap is sourced from config (d7.C, SOFT-1361) rather
    # than the bare ``_DEPTH_CAP`` literal. The default (3) mirrors ``_DEPTH_CAP`` and the
    # byte-stable "depth 3" hint below; the redteam suite pins that they agree.
    from scigent.config import ScigentConfig

    config = ScigentConfig.from_env()
    if (refused := _depth.depth_refusal(_current_depth(), config)) is not None:
        return refused

    parent_ctx = _resolve_parent_context()
    if not parent_ctx:
        return {
            "ok": False,
            "error": "no_parent_context",
            "hint": "delegate_task must be invoked from inside a ScigentAgent conversation.",
        }
    if (refused := _autonomy_refusal(parent_ctx)) is not None:
        return refused  # Q5 first, with its own wording (the gate below re-applies it as part of its rule)
    # Q5 + X3: one rule (mode 0 has no children; the depth cap on the ONE counter).
    depth, refused = _spawn_gate(parent_ctx, config)
    if refused is not None:
        return refused
    # The child's scope, fixed directory and contract, refused synchronously when invalid.
    brief = {
        "task": task_brief,
        "persona": persona,
        "tool_allowlist": tool_allowlist,
        "active_dir": active_dir,
        "contract": contract,
    }
    scope = _brief_scope(brief, parent_ctx=parent_ctx, config=config)
    if "error" in scope:
        return dict(scope["error"])
    bind = _child_bind_kwargs(scope)
    if background is None:
        # SOFT-2844: the HOST backgrounds BY DEFAULT; anything deeper never does.
        #
        # `background` is model-facing (SOFT-2871 review, Q1): an OMITTED value defaults a host
        # delegation to background so the host stays free to keep working — but the model MAY pass
        # `background=false` when the very next step hard-depends on the result inline (the bundled
        # `brainstorm` skill's dependent tracks do exactly this). This is "background by default", not
        # "always background": an earlier cut stripped the parameter from the advertised schema to force
        # it, which silently broke that inline-dependent pattern, so the knob is advertised again and its
        # depth-0-only semantics documented in the manifest.
        #
        # Depth stays load-bearing, and must: a backgrounded GRANDCHILD is an orphan. Delivery is keyed
        # on `parent_session_id`, so if the parent — itself a child — returns first, the finished
        # grandchild has nowhere to deliver its ChildFinishedEvent. Resolving depth>0 to False here keeps
        # that case a working synchronous delegation instead of the `background_requires_host` refusal.
        #
        # `launch_campaign` (scigent/schedulers/api.py) passes `background=False` explicitly, because a
        # campaign runs its children SEQUENTIALLY and reads each child's result inline.
        background = _current_depth() == 0
    if scope["code_dev_child"] and not (background and _current_depth() > 0):
        # Q4: a code-dev child runs on the fan-out substrate only (a B fan-out of width 1).
        return _delegate_code_dev_child(
            brief=brief,
            background=background,
            parent_ctx=parent_ctx,
            config=config,
            max_iterations=max_iterations,
        )
    if background:
        # Host-only (same backstop as delegate_parallel): a delegated child must not background work — a
        # backgrounded grandchild whose parent returns first is an orphan with nowhere to deliver.
        if _current_depth() > 0:
            return {
                "ok": False,
                "error": "background_requires_host",
                "hint": "delegate_task(background=True) is host-only; a delegated child cannot background work.",
            }
        # Wave 2 Q-11 (SCIGENT_FANOUT_SINGLE + SCIGENT_PERSISTENT_SESSIONS): a background child as a
        # background subagent of the host's OWN live process. Both config reads short-circuit first, so
        # with either flag off this is two attribute reads and the wave-1 launch below.
        if config.fanout_single and config.persistent_sessions:
            single_route = route_single_delegate(
                background=True,
                persona=persona,
                scope=scope,
                config=config,
                host_session_id=str(parent_ctx["parent_session_id"]),
            )
            if single_route == "in_host":
                return _launch_in_host_child(
                    task_brief=task_brief,
                    persona=persona,
                    tool_allowlist=tool_allowlist,
                    max_iterations=max_iterations,
                    scope=scope,
                    parent_ctx=parent_ctx,
                    config=config,
                )
        return _spawn_background_child(
            task_brief=task_brief,
            persona=persona,
            tool_allowlist=tool_allowlist,
            max_iterations=max_iterations,
            config=config,
            parent_ctx=parent_ctx,
            tree_deadline=None,
            rollup_cost_to_parent=True,
            **bind,
        )
    if depth > 0 and config.fanout_mode != "legacy":
        # X3 + inline-stacking fix: a delegated child's own delegate runs as a fan-out child (same B
        # when it can adopt it, else a new B), awaited here, instead of an inline kernel child with
        # its own CLI per level.
        return _run_nested_delegation(
            briefs=[brief], parent_ctx=parent_ctx, config=config, max_iterations=max_iterations
        )[0]
    seen_child: dict[str, str] = {}
    try:
        result = _run_one_brief(
            task_brief=task_brief,
            persona=persona,
            tool_allowlist=tool_allowlist,
            max_iterations=max_iterations,
            config=config,
            parent_ctx=parent_ctx,
            rollup_cost_to_parent=True,
            on_session_id=lambda sid: seen_child.__setitem__("id", str(sid)),
            **bind,
        )
    finally:
        # DL-2: the foreground child's run is over — including when it raised; drop its deadline
        # watchdog (the background rail does the same when its worker thread exits).
        _cancel_deadline_watchdog(seen_child.get("id"))
    if not result.get("pending"):
        resolved_cost_usd = _child_finished_cost_usd(
            str(result.get("child_session_id") or ""),
            float(result.get("cost_usd", 0.0) or 0.0),
            db=None,
        )
        _log_child_cost_rollup(str(parent_ctx["parent_session_id"]), resolved_cost_usd)
    return result


# SOFT-2871 review (Q1): `background` is MODEL-FACING. An earlier SOFT-2844 cut popped it from the
# advertised schema to force always-background, but that silently broke the bundled `brainstorm` skill,
# whose dependent tracks pass `background=false` to get a result inline for the next step (the strip did
# not even reliably force background — there is no jsonschema enforcement on the kernel dispatch path, so a
# model that still emitted the param was honored, making the behaviour model-dependent). The knob is left
# on the derived schema; the manifest documents "defaults to background; pass false only when the next
# step hard-depends on the result." Depth still governs orphan safety in the body regardless.


@bio_tool()
@_redact_public_delegation_costs
def check_delegations() -> dict[str, Any]:
    """Read-only snapshot of the CURRENT host session's delegation tree (h7 query reuse, SOFT-1514).

    Resolves the live host session via the parent-context ContextVar (the same one delegate_task reads),
    walks DOWN ``parent_session_id`` with the h7 query layer, and reports the host's DIRECT children (the
    host root itself is always unstamped/'active' — the long-lived-host invariant — so it is excluded).
    Cost remains in the operator tree and ledger, but is omitted from this model-facing snapshot.
    """
    parent_ctx = _resolve_parent_context()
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
    shared by :func:`get_delegation_result` and :func:`resume_delegation`).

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


#: The status an INHERITED result carries. Deliberately not one of the delegation lifecycle's own
#: words: ``completed``/``error``/``stopped`` describe how a run this host owns ENDED, and none of
#: them is a fact about a record read across a share. What is true of every one of these, whatever
#: the sharer's specialist was doing when the link was published, is that the record cannot move
#: again — the watermark is fixed, so this is the whole of what will ever be readable here.
_FROZEN_STATUS = "frozen"

# NO ``cost_usd``, and its absence is the honest answer rather than an omission. The dollars
# spent on this session are the SHARER's: the caller neither authorized nor was billed for
# them, and reporting another account's spend through a read granted by a link is a disclosure
# the link never made. It would also reach nobody — ``_redact_public_delegation_costs`` strips
# every cost key from this function's return before the model sees it — so computing it would
# be a cross-account financial read with no reader at all.


def _artifact_manifest_for_child(
    db: Any,
    child_session_id: str,
    row: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the bounded completion manifest from the already-recorded artifact root."""
    try:
        from scigent.config import ScigentConfig

        config = ScigentConfig.from_env()
        effective_max = min(
            config.delegation_evidence_max_page_bytes,
            (config.max_result_size_chars - 4096) // 2,
        )
        byte_limit = min(config.delegation_manifest_page_bytes, effective_max)
        if byte_limit < 0:
            byte_limit = 0
        child_row = row if row is not None else db.get_session(child_session_id)
        artifact_dir = child_row.get("artifact_dir") if isinstance(child_row, Mapping) else None
        if byte_limit < 512:
            artifact_dir = None
        return build_artifact_manifest(
            child_session_id=child_session_id,
            artifact_dir=str(artifact_dir) if artifact_dir else None,
            byte_limit=byte_limit,
        )
    except Exception:  # noqa: BLE001 — artifact discovery must never void completed work
        empty_body = json.dumps(
            {"fragment": None, "records": []},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return {
            "version": 1,
            "child_session_id": child_session_id,
            "entries": [],
            "has_more": False,
            "next_cursor": None,
            "page_bytes": len(empty_body.encode("utf-8")),
            "byte_limit": 4096,
            "skipped_entries": 0,
            "degradation": {
                "code": "artifact_manifest_scan_failed",
                "detail": "Artifact root could not be scanned.",
            },
            "reader": {
                "tool": "read_delegation_evidence",
                "view": "artifacts",
                "child_session_id": child_session_id,
            },
        }


@bio_tool()
def read_delegation_evidence(
    child_session_id: str,
    view: Literal["transcript", "tools", "artifacts"],
    cursor: str | None = None,
    roles: list[Literal["assistant", "user"]] | None = None,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """Read one lineage-gated, byte-bounded page of a descendant's recorded evidence."""
    parent_ctx = _resolve_parent_context()
    if not parent_ctx:
        return {
            "ok": False,
            "error": "no_parent_context",
            "hint": "read_delegation_evidence must be invoked from inside a ScigentAgent conversation.",
        }
    host_session_id = str(parent_ctx["parent_session_id"])
    child_session_id = str(child_session_id or "")
    if not child_session_id or child_session_id == host_session_id:
        return {
            "ok": False,
            "error": "not_your_delegation",
            "hint": "Pass the child_session_id of a sub-task you delegated this session.",
        }

    from scigent.state.db import get_state_db

    db = get_state_db()
    row = db.get_session(child_session_id)
    if row is None:
        return {"ok": False, "error": "unknown_session", "child_session_id": child_session_id}
    if not _is_delegation_descendant(db, child_session_id, host_session_id):
        return {
            "ok": False,
            "error": "not_your_delegation",
            "child_session_id": child_session_id,
            "hint": "That session is not a delegation under your current session.",
        }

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


# ``bio_tool`` cannot infer item enums from ``list[Literal[...]]``.
read_delegation_evidence.input_schema["properties"]["roles"]["items"] = {  # type: ignore[attr-defined]
    "type": "string",
    "enum": ["assistant", "user"],
}


@bio_tool()
@_redact_public_delegation_costs
def get_delegation_result(child_session_id: str) -> dict[str, Any]:
    """Read-only retrieval of a delegated child's FULL final text (SOFT-1514 fast-follow).

    Lineage-guarded: only a descendant of the CURRENT host session is readable (never the host's own
    transcript, never an unrelated session). Reuses the durable child transcript (``load_transcript``).
    """
    parent_ctx = _resolve_parent_context()
    if not parent_ctx:
        return {
            "ok": False,
            "error": "no_parent_context",
            "hint": "get_delegation_result must be invoked from inside a ScigentAgent conversation.",
        }
    host_session_id = str(parent_ctx["parent_session_id"])
    child_session_id = str(child_session_id or "")
    if not child_session_id or child_session_id == host_session_id:
        # The host's own session id is published as parent_session_id — never let it read itself.
        return {
            "ok": False,
            "error": "not_your_delegation",
            "hint": "Pass the child_session_id of a sub-task you delegated this session.",
        }

    from scigent.state.db import get_state_db

    db = get_state_db()
    row = db.get_session(child_session_id)
    if row is None:
        return {"ok": False, "error": "unknown_session", "child_session_id": child_session_id}

    if not _is_delegation_descendant(db, child_session_id, host_session_id):
        return {
            "ok": False,
            "error": "not_your_delegation",
            "child_session_id": child_session_id,
            "hint": "That session is not a delegation under your current session.",
        }
    text_result = _final_assistant_text(db.load_transcript(child_session_id))
    exit_reason = row.get("exit_reason")
    partial_result = partial_result_descriptor(exit_reason, child_session_id)
    status = "stopped" if partial_result is not None else (row.get("status") or "active")
    interrupted = status == _INTERRUPTED_STATUS
    fanout_child = _is_fanout_row(row)
    ready = status not in {"active", _LATE_RETURN_PENDING_STATUS} and not interrupted
    authorized_result: dict[str, Any] = {
        "ok": True,
        "child_session_id": child_session_id,
        "persona": row.get("active_agent_id") or "?",
        "status": status,
        "ready": ready,
        # Wave 2: a fan-out child is never resumable (resume_not_supported_for_fanout, OQ-4).
        "resumable": interrupted and not fanout_child,
        "exit_reason": exit_reason,
        "cost_usd": db.session_cost_usd(child_session_id),
        "text": text_result,
    }
    if ready:
        authorized_result["artifact_manifest"] = _artifact_manifest_for_child(db, child_session_id, row)
    if interrupted and fanout_child:
        authorized_result["note"] = (
            "child's fan-out process was lost mid-run; the text above is its PARTIAL work. "
            "It cannot be resumed: delegate the remainder as a new task."
        )
    elif interrupted:
        authorized_result["note"] = (
            "child was interrupted mid-run; the text above is its PARTIAL work. "
            "Call resume_delegation(child_session_id) to continue it."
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


# ---------------------------------------------------------------------------------------------
# SOFT-3118: what a stop does BESIDES setting the cooperative Event.
#
# A cancel Event on its own strands the child's work twice over: its partial findings are never
# reported, and any background run it submitted keeps executing with nobody left to read it. The
# three helpers below are the two teardown effects plus the manifest-derived tool filter for the
# hand-back turn. They are deliberately separate functions so each degrades on its own — a missing
# subsystem must cost exactly its own effect and nothing else.
# ---------------------------------------------------------------------------------------------


def _is_parked(status: str) -> bool:
    """Whether the child is PARKED — held by the gateway with no turn in flight.

    There is nothing to wind down in that state: driving a "report what you have" turn on a parked
    child would be a turn the stop INVENTED, on a child whose real answer is still pending. Cancel
    its run, report honestly, done. (A function, not a module constant, because ``_PENDING_STATUS``
    is defined further down this module and would be unbound at import time here.)
    """
    return status in {*_PENDING_STATUSES, "awaiting_parent_approval"}


#: Wind-down bounds. Iterations first: the child is being asked to summarize what it already has, so
#: a handful of iterations is the whole budget — enough to read back one local artifact it wrote and
#: answer, nowhere near enough to start something.
_WINDDOWN_ITERATION_CAP = 3
#: ...and a wall clock over the top, so a wedged provider call cannot make the teardown unbounded.
#: Set on BOTH child and tree deadlines: a retained child's tree deadline is already in the past, and
#: `_delegation_stop` reads it at the loop head, so leaving it alone would abort the turn instantly.
_WINDDOWN_DEADLINE_S = 120.0
#: How long the wind-down waits for the cooperative stop to actually land (the child's own run to
#: return) before giving up. It cannot drive a turn before then: `run_conversation` on an agent
#: already inside one would interleave two turns on a single message list. Generous because the
#: cooperative remainder is real — a child inside a duckdb/polars call is not interruptible at all.
_WINDDOWN_SETTLE_WAIT_S = 180.0
_WINDDOWN_POLL_S = 0.05

#: The exit reason a stop-induced interruption carries (SOFT-3118 delivery residual). A member of
#: ``query._STOPPED_EXIT_REASONS``, which is what makes ``_background_summary`` narrate "STOPPED"
#: instead of "FAILED" — spelled as the literal the kernel's own interrupt paths stamp
#: (``agent.py``), so the two rails cannot drift into two spellings of one stop.
_STOP_EXIT_REASON = "interrupted_by_user"


def _durable_clean_finish(row: Mapping[str, Any]) -> bool:
    """Whether durable lifecycle and exit merit both prove a successful terminal result."""
    reason = str(row.get("exit_reason") or "") or None
    return str(row.get("status") or "") == "completed" and reason is not None and classify_exit(reason).delivered_ok


@dataclass
class _WinddownDelivery:
    """One stopped child's terminal-delivery ownership (SOFT-3118): WHERE its event goes, and what
    the watcher tried to publish while this rail held the claim.

    The address is CAPTURED, never re-derived. ``_publish_winddown_handback`` used to read the parent
    session id back out of the child's row inside a bare ``except`` that degraded to ``{}``, and then
    returned without publishing because it had no parent — while the watcher had already declined for
    exactly this child. Net zero terminal events, and a host that waits forever on a task it thinks is
    still running. So everything structurally required to ADDRESS the event is read once, in
    ``stop_delegation``, from a row it has already read successfully, and travels with the claim; only
    the CONTENT (hand-back text, durable exit reason) is re-read later, where degrading is fine.

    ``withheld`` is the watcher's own emit, stored — not dropped — when it finds the claim held. A
    release therefore never loses an event: whoever hands delivery back replays it (see
    ``_hand_delivery_back``). Without that, every release path would be a coin flip on whether the
    watcher had already reached its emit.
    """

    parent_session_id: str
    persona: str
    task_id: str
    withheld: Callable[[], None] | None = None
    generation: int | None = None
    watcher_seen: bool = False
    published: bool = False


#: SOFT-3118 delivery ownership: ``child_session_id -> _WinddownDelivery`` for the children whose ONE
#: terminal ``ChildFinishedEvent`` belongs to their wind-down rail rather than to the background
#: watcher (see ``_emit_child_finished`` / ``_publish_winddown_handback``).
#:
#: Deliberately NOT ``stop_registry.winding_down``. The watcher's finally runs ``unregister`` FIRST and
#: reaches its emit several steps later, while the wind-down clears its ACTIVE marker the instant the
#: hand-back turn returns — so a fast hand-back clears that marker before the watcher reads it and
#: BOTH rails publish, the contradictory double-terminal the pending-suppression already forbids for a
#: parked child.
#:
#: Entries are keyed by RUN generation, not just session. A resumed child reuses its durable session
#: id while its previous background watcher may still be between run-return and emit; keeping the old
#: generation lets that late watcher die safely against its own published latch while a second stop
#: owns a fresh entry. No lock is held while a watcher or wind-down publishes.
_WINDDOWN_DELIVERY: dict[tuple[str, int], _WinddownDelivery] = {}
_WINDDOWN_CURRENT_GENERATION: dict[str, int] = {}
_WINDDOWN_GENERATION_SEQUENCE = 0
_WINDDOWN_DELIVERY_LOCK = threading.Lock()
_WINDDOWN_THREAD_GENERATION: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "winddown_delivery_generation", default=None
)


def _start_winddown_delivery_generation(child_session_id: str) -> int:
    """Start one run's delivery scope, leaving older scopes alive for their late watchers."""
    global _WINDDOWN_GENERATION_SEQUENCE

    with _WINDDOWN_DELIVERY_LOCK:
        _WINDDOWN_GENERATION_SEQUENCE += 1
        generation = _WINDDOWN_GENERATION_SEQUENCE
        _WINDDOWN_CURRENT_GENERATION[child_session_id] = generation
        return generation


def _winddown_generation_locked(child_session_id: str, generation: int | None = None) -> int:
    """Resolve a generation while ``_WINDDOWN_DELIVERY_LOCK`` is held."""
    global _WINDDOWN_GENERATION_SEQUENCE

    if generation is not None:
        return generation
    thread_generation = _WINDDOWN_THREAD_GENERATION.get()
    if thread_generation is not None:
        return thread_generation
    current = _WINDDOWN_CURRENT_GENERATION.get(child_session_id)
    if current is not None:
        return current
    _WINDDOWN_GENERATION_SEQUENCE += 1
    current = _WINDDOWN_GENERATION_SEQUENCE
    _WINDDOWN_CURRENT_GENERATION[child_session_id] = current
    return current


def _winddown_current_generation(child_session_id: str) -> int:
    with _WINDDOWN_DELIVERY_LOCK:
        return _winddown_generation_locked(child_session_id)


def _claim_winddown_delivery(child_session_id: str, delivery: _WinddownDelivery) -> bool:
    """Take this child's terminal delivery away from the watcher. Test-and-set; True iff taken.

    False means somebody already owns it (a second stop on a child whose wind-down has run), in which
    case the caller owns nothing and must NOT release.
    """
    if not child_session_id:
        return False
    with _WINDDOWN_DELIVERY_LOCK:
        generation = _winddown_generation_locked(child_session_id, delivery.generation)
        delivery.generation = generation
        key = (child_session_id, generation)
        if key in _WINDDOWN_DELIVERY:
            return False
        _WINDDOWN_DELIVERY[key] = delivery
        return True


def _withhold_for_winddown(
    child_session_id: str,
    replay: Callable[[], None],
    *,
    generation: int | None = None,
) -> bool:
    """The WATCHER's door. True = the wind-down owns delivery, so this emit is withheld — and stored.

    Storing rather than dropping is what makes every release path safe: the emit is replayed verbatim
    (completion timing intact) if delivery is ever handed back.
    Both the check and the store happen under one lock hold, so a release racing this either sees the
    stored emit or has already removed the entry — in which case this returns False and the watcher
    publishes itself. Exactly one event, either way.
    """
    if not child_session_id:
        return False
    with _WINDDOWN_DELIVERY_LOCK:
        resolved_generation = _winddown_generation_locked(child_session_id, generation)
        key = (child_session_id, resolved_generation)
        owner = _WINDDOWN_DELIVERY.get(key)
        if owner is None:
            return False
        owner.watcher_seen = True
        if owner.published:
            # The wind-down already delivered this generation. Retire the latch and suppress this
            # late watcher; replaying it would be a second terminal event.
            _WINDDOWN_DELIVERY.pop(key, None)
            return True
        owner.withheld = replay
        return True


def _release_winddown_delivery(child_session_id: str, *, generation: int | None = None) -> Callable[[], None] | None:
    """Give delivery back to the watcher. Returns its WITHHELD emit, which the caller MUST run."""
    with _WINDDOWN_DELIVERY_LOCK:
        resolved_generation = _winddown_generation_locked(child_session_id, generation)
        owner = _WINDDOWN_DELIVERY.pop((child_session_id, resolved_generation), None)
    return None if owner is None else owner.withheld


def _hand_delivery_back(child_session_id: str, *, generation: int | None = None) -> None:
    """Release the claim AND publish whatever the watcher was not allowed to. Never raises.

    The only correct way to decline ownership after claiming it. A bare release is not enough: the
    watcher emits ONCE, so if it already ran while the claim was held, nothing will publish again on
    its own and the host hangs — which is the very failure the claim exists to avoid, inverted.
    """
    replay = _release_winddown_delivery(child_session_id, generation=generation)
    if replay is None:
        return
    logger.debug("stop_delegation: handing %s back to the watcher — replaying its withheld emit", child_session_id)
    try:
        replay()
    except Exception:  # noqa: BLE001 — a replay that raises must not take the wind-down thread with it
        logger.warning("stop_delegation: withheld emit for %s could not be replayed", child_session_id, exc_info=True)


def _winddown_delivery_owner(child_session_id: str, *, generation: int | None = None) -> _WinddownDelivery | None:
    """The wind-down rail's captured address for this child, or None when it owns no delivery."""
    with _WINDDOWN_DELIVERY_LOCK:
        resolved_generation = _winddown_generation_locked(child_session_id, generation)
        return _WINDDOWN_DELIVERY.get((child_session_id, resolved_generation))


def _winddown_owns_delivery(child_session_id: str) -> bool:
    """Whether this child's terminal event belongs to its wind-down rail, not to the watcher."""
    with _WINDDOWN_DELIVERY_LOCK:
        generation = _winddown_generation_locked(child_session_id)
        return (child_session_id, generation) in _WINDDOWN_DELIVERY


def _mark_winddown_delivery_published(child_session_id: str, *, generation: int | None = None) -> None:
    """Latch a published generation until its watcher has crossed, then retire it safely."""
    with _WINDDOWN_DELIVERY_LOCK:
        resolved_generation = _winddown_generation_locked(child_session_id, generation)
        key = (child_session_id, resolved_generation)
        owner = _WINDDOWN_DELIVERY.get(key)
        if owner is None:
            return
        owner.published = True
        if owner.watcher_seen:
            _WINDDOWN_DELIVERY.pop(key, None)


def _reset_winddown_delivery_for_tests() -> None:
    """Clear the delivery latch — test-only (module state would otherwise leak across cases)."""
    global _WINDDOWN_GENERATION_SEQUENCE

    with _WINDDOWN_DELIVERY_LOCK:
        _WINDDOWN_DELIVERY.clear()
        _WINDDOWN_CURRENT_GENERATION.clear()
        _WINDDOWN_GENERATION_SEQUENCE = 0


def _winddown_delivery_address(row: Mapping[str, Any] | None, child_session_id: str) -> _WinddownDelivery | None:
    """The address the wind-down rail would publish this child's terminal event to, or None.

    None means **the watcher keeps delivery**, and it is returned for two unrelated reasons that
    share one remedy — declining is always safe, because the watcher's rail is the one that worked
    before this feature existed:

    * **No readable row / no parent session id.** ``ChildFinishedEvent`` is addressed to a parent
      session and the gateway queues it under that key, so an unaddressable event is not a degraded
      delivery, it is no delivery. Never claim what cannot be published.
    * **An unparseable ``delegate_runtime``.** Fail SAFE rather than guess.
    """
    if not isinstance(row, Mapping):
        return None
    raw = row.get("delegate_runtime")
    if raw is None:
        runtime: Mapping[str, Any] = {}
    else:
        try:
            decoded = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            logger.warning(
                "stop_delegation: %s has an unreadable delegate_runtime; leaving delivery with the watcher",
                child_session_id,
            )
            return None
        if not isinstance(decoded, Mapping):
            return None
        runtime = decoded
    parent_session_id = str(row.get("parent_session_id") or "")
    if not parent_session_id:
        logger.warning(
            "stop_delegation: %s has no parent session — its terminal event cannot be addressed, so the "
            "wind-down does not take delivery for it",
            child_session_id,
        )
        return None
    return _WinddownDelivery(
        parent_session_id=parent_session_id,
        persona=str(row.get("active_agent_id") or "") or "delegated_worker",
        # The persisted background handle (SOFT-2464) is what correlates the terminal notice with the
        # "delegated" narration the host already printed. A child stopped through a door that never had
        # one degrades to a synthetic handle rather than losing the delivery: `child_session_id` is the
        # retrieval key that actually matters, and the field is non-optional on the event.
        task_id=str(runtime.get("background_task_id") or "") or f"winddown-{child_session_id[:8]}",
    )


def _read_winddown_delivery(child_session_id: str) -> _WinddownDelivery | None:
    """:func:`_winddown_delivery_address` for a caller that has not already read the child's row.

    Never raises: a read fault means the watcher keeps delivery, which is the pre-SOFT-3118 behaviour.
    """
    try:
        from scigent.state.db import get_state_db

        row = get_state_db().get_session(child_session_id)
    except Exception:  # noqa: BLE001 — an unreadable row must not claim a delivery it cannot address
        logger.warning("stop_delegation: could not read %s to address its hand-back", child_session_id, exc_info=True)
        return None
    return _winddown_delivery_address(row, child_session_id)


class _WinddownDeliveryClaim:
    """The handle :func:`_winddown_delivery_claim` yields. ``hand_to_winddown`` is the ONLY way to keep
    a claim past the ``with`` block."""

    __slots__ = ("child_session_id", "generation", "held")

    def __init__(self, child_session_id: str, *, generation: int, held: bool) -> None:
        self.child_session_id = child_session_id
        self.generation = generation
        self.held = held

    def hand_to_winddown(self) -> None:
        """A wind-down thread is running and owns the release from here on."""
        self.held = False


@contextmanager
def _winddown_delivery_claim(child_session_id: str, delivery: _WinddownDelivery | None) -> Any:
    """Hold this child's terminal delivery for the duration of a stop teardown (SOFT-3118 / F2).

    **Why a context manager and not two calls.** The claim must be taken BEFORE
    ``stop_child_execution`` — which aborts the child's in-flight model IO and can make its run return
    immediately — or a child that returns inside the ~60 lines between the two emits a contentless
    ``FAILED — StreamAborted`` from the watcher and then a second, contradictory ``STOPPED before
    finishing`` from the wind-down. That widens the claim across every remaining ``return`` in
    ``stop_delegation``, and a MISSED release there is worse than the double event: the watcher stays
    suppressed forever and the host waits on a task nobody will ever finish it. A ``with`` block cannot
    miss one, including on an exception.

    ``delivery=None`` claims nothing (see :func:`_winddown_delivery_address`) and the block is inert.
    """
    held = delivery is not None and _claim_winddown_delivery(child_session_id, delivery)
    generation = (
        delivery.generation
        if delivery is not None and delivery.generation is not None
        else _winddown_current_generation(child_session_id)
    )
    claim = _WinddownDeliveryClaim(child_session_id, generation=generation, held=held)
    generation_token = _WINDDOWN_THREAD_GENERATION.set(generation)
    try:
        yield claim
    finally:
        try:
            if claim.held:
                _hand_delivery_back(child_session_id, generation=claim.generation)
        finally:
            _WINDDOWN_THREAD_GENERATION.reset(generation_token)


#: The wind-down prompt. Asks for a HAND-BACK, not for progress: the child is being torn down, and
#: anything it starts now is work nobody will collect. Names the tool restriction explicitly so the
#: model does not spend an iteration discovering that its heavy tools are gone.
_WINDDOWN_NUDGE = (
    "You are being STOPPED. Do not start any new work, do not submit any job, and do not open any "
    "new investigation — heavy tools have been withdrawn for this turn. In this one "
    "final turn, report what you already have: findings so far, any numbers you established, the "
    "paths of any artifacts you wrote, and what remained unfinished. If you have nothing, say so "
    "plainly in one line."
)


def _abort_child_inflight_io(child_session_id: str) -> tuple[bool, str | None]:
    """Abort the child's in-flight model IO (SOFT-3118). Returns ``(aborted, degraded_reason)``.

    The cooperative Event is only read at the kernel loop head, so a child blocked in a long provider
    call keeps that call — and its cost — for as long as the provider takes. Cutting the socket is the
    one part of "stop now" that is genuinely enforceable; in-process Python compute is not (see
    :func:`stop_delegation`). Lazy import + ``ImportError`` degrade, same discipline as the run cancel.
    """
    try:
        from scigent.model.inflight import abort_inflight
    except ImportError:
        return False, "inflight_abort_unavailable"
    try:
        return bool(abort_inflight(child_session_id)), None
    except Exception:  # noqa: BLE001 — best-effort; the Event below is still set either way
        logger.warning("stop_delegation: abort_inflight failed for %s", child_session_id, exc_info=True)
        return False, "inflight_abort_failed"


@dataclass(frozen=True)
class ChildStopOutcome:
    """What one child's teardown actually achieved (SOFT-3152). Reported, never inferred.

    ``inflight_io_aborted``  whether a live model stream was actually cut.
    ``signalled``      whether a LIVE child in this process received the cooperative stop. False means
                       nothing was signalled — an orphan, or a child that had already exited — and the
                       caller must not report a stop it did not cause.
    ``degraded``       teardown effects that could not be ATTEMPTED (a missing sibling module, a
                       lookup fault). Named rather than swallowed, or an envelope built from this
                       claims a completeness it does not have.
    """

    inflight_io_aborted: bool
    signalled: bool
    degraded: list[str]


def stop_child_execution(child_session_id: str, *, user_requested: bool = True) -> ChildStopOutcome:
    """Perform the ENFORCEABLE part of a stop on one delegated child. The teardown core (SOFT-3152).

    Extracted from :func:`stop_delegation`, whose steps 1-3 these were, because that is where
    every effect of SOFT-3118 lived — INSIDE a tool the model calls. So the UI's Stop button, which
    reaches ``gateway.interrupt`` -> ``ScigentAgent.interrupt`` -> ``cancel_background_children``, only
    ever set the cooperative Event: a child stopped from the UI kept its background runs, finished its
    in-flight completion, and sat out its remaining tool batch. Worse, the stop killed the very host
    turn that was the only thing that could have called ``stop_delegation``. One core, two doors.

    The three effects, in this order and unconditionally:

    1. **Record the stop durably** in ``sessions.stop_requested_at``. The only effect that outlives the
       child's thread, and so the only one that reaches a delegate PARKED on ``awaiting_background``
       — which owns no Event, no thread and no registry entry, while its background run goes on.
    2. **Record and deliver the cooperative stop** through ``stop_registry.request_stop``, which sets the child's
       Event AND latches its ``_interrupt_requested`` (SOFT-3152), and records the request so
       ``stop_state`` stops answering ``running`` for a child the user has already stopped. Local-script
       runs owned by the child are registered stop resources, so this also cancels them.
    3. **Abort its in-flight model IO** — the one part of "stop now" that is enforceable rather than
       cooperative (a stream otherwise runs to the SDK's ``read`` timeout, up to ten minutes).

    Deliberately does NOT drive the wind-down turn: that is a separate, one-shot, thread-spawning
    effect with a gateway dependency, and its own scheduling rules (skipped for a PARKED child, never
    re-entered). Callers that want it call :func:`_schedule_winddown` after this, as both doors do.

    **A caller that will schedule a wind-down must take the SOFT-3118 delivery claim before calling
    this** (:func:`_winddown_delivery_claim`), not after. Effect 3 can make the child's run return
    immediately, and the watcher publishes the instant it does — so a claim taken afterwards races a
    contentless terminal event out the door and the wind-down then contradicts it. A caller that will
    NOT schedule one (the parked-child sweep in :func:`stop_delegated_descendants`) must claim nothing:
    a claim with no thread behind it suppresses the child's only terminal event forever.

    ``user_requested=False`` (DL-3: the background rail reaping a child past its deadline) skips the
    durable marker and does not record the RAM request: a deadline teardown is not a USER stop, and
    recording one would make ``_stop_requested_on_record`` narrate the timeout as "stopped".

    Never raises: every effect degrades to a named reason rather than failing the stop.
    """
    degraded: list[str] = []
    if not user_requested:
        signalled = stop_registry.request_stop(child_session_id, record=False)
        io_aborted, io_degraded = _abort_child_inflight_io(child_session_id)
        return ChildStopOutcome(
            inflight_io_aborted=io_aborted, signalled=signalled, degraded=[io_degraded] if io_degraded else []
        )
    # SOFT-3152: the DURABLE leg, and the only one that reaches a child with no live thread. The three
    # other effects and the Event below are all RAM-scoped, so a delegate parked on
    # `awaiting_background` — already unregistered from both `_BG_POOL` and `stop_registry` when its
    # run returned — was previously untouched by every one of them: the gateway would wake it on its
    # job's completion and drive a full agent turn for work the user had already cancelled. Written
    # BEFORE the cooperative signal so a child racing to its next wake cannot slip past an unwritten
    # marker. Best-effort by design: a DB hiccup must degrade the stop, never fail it.
    try:
        from scigent.state.db import get_state_db  # lazy, matching every other state.db use here

        get_state_db().mark_session_stop_requested(child_session_id)
    except Exception:  # noqa: BLE001 — a durable-marker failure must not strand the RAM-level stop
        logger.warning("stop_delegation: could not durably mark %s stopped", child_session_id, exc_info=True)
        degraded.append("durable stop marker not written")
    signalled = stop_registry.request_stop(child_session_id)
    # The abort can synchronously end the run and invoke `_handle_interrupted_child`. Both stop legs
    # therefore exist before it: if this thread dies after the durable write, that leg still classifies
    # the exit; if it dies after the RAM request, the live child also sees the cooperative signal. No
    # stop-registry lock or DB handle is held across provider abort callbacks.
    io_aborted, io_degraded = _abort_child_inflight_io(child_session_id)
    if io_degraded:
        degraded.append(io_degraded)
    return ChildStopOutcome(
        inflight_io_aborted=io_aborted,
        signalled=signalled,
        degraded=degraded,
    )


def live_delegated_children(parent_session_id: str, *, max_depth: int = 8) -> list[str]:
    """The session ids of every live delegated DESCENDANT of ``parent_session_id`` (SOFT-3152).

    Joins the two halves of the cancel plumbing: the background pool knows a host's children only as
    cancel Events (registered at LAUNCH, before a child has a session id), and the stop registry knows
    which live child owns each Event. Neither alone can answer "which sessions do I have to tear
    down", which is why the UI stop could only ever set Events.

    Walks the tree, because a grandchild's background runs cost exactly as much as a child's and the
    Event fan-out reaches a child WITHOUT running its own interrupt — so nothing else would reach one.
    ``max_depth`` and the visited set bound the walk; a session is never its own ancestor, so the set
    is belt-and-braces against a registry that has been corrupted rather than against a real cycle.

    Ordering is parent-before-child (breadth-first), so a caller tearing children down in order stops
    the delegator before the delegated — a child stopped first could otherwise be re-driven by a
    parent that has not been told yet.
    """
    seen: set[str] = set()
    ordered: list[str] = []
    frontier = [parent_session_id]
    for _ in range(max_depth):
        if not frontier:
            break
        next_frontier: list[str] = []
        for sid in frontier:
            for child_sid in stop_registry.sessions_for_events(_BG_POOL.child_events(sid)):
                if child_sid in seen or child_sid == parent_session_id:
                    continue
                seen.add(child_sid)
                ordered.append(child_sid)
                next_frontier.append(child_sid)
        frontier = next_frontier
    return ordered


def delegated_descendant_states(parent_session_id: str, *, max_depth: int = 8) -> dict[str, str]:
    """``{session_id: status}`` for every delegated descendant of ``parent_session_id`` (SOFT-3152).

    The other half of :func:`live_delegated_children`, and the half a RAM walk structurally cannot
    produce. A delegate parked on ``awaiting_background`` submitted an async job and RETURNED, so its
    ``finally`` already dropped it from ``_BG_POOL`` and from the stop registry — it owns no Event and
    no thread. Enumerating it therefore has to go to the durable lineage instead, or the UI's Stop
    button cannot reach the single most expensive child there is: one whose background run is still
    running with nobody left to read it.

    Returns EVERY delegate descendant with its durable status rather than only the parked ones,
    because the RAM walk misses a second population too: a RESUMED child is registered with the stop
    registry but never with ``_BG_POOL`` (``register_child`` runs only on the background spawn path),
    so ``live_delegated_children`` cannot see it — while ``_bind_child_stream_callbacks`` still fences
    its stream. Fenced but not torn down is the "silent lie" this issue is about, inverted. Caller
    classifies: live by the registry, parked by ``status``.

    Walks the same tree, bounded the same way, for the same reason (a parked GRANDchild bills
    identically). Best-effort and total: a lineage read that fails yields the children found so far
    rather than failing the stop.
    """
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


def stop_delegated_descendants(
    parent_session_id: str, *, gateway: Any = None, live_children: list[str] | None = None
) -> list[str]:
    """Run the stop teardown on every delegated descendant of a session that can still cost (SOFT-3152).

    What ``gateway.interrupt`` calls, so the UI's Stop button performs the same teardown as the
    ``stop_delegation`` tool instead of only setting an Event. Returns the children it stopped — a
    caller reporting "did anything stop?" must count these, since a background child deliberately
    outlives the turn that launched it and is frequently the ONLY thing a stop reaches.

    TWO populations, because neither index alone covers the children that are still spending:
    :func:`live_delegated_children` (RAM: has a thread, has an Event) and
    :func:`delegated_descendant_states` (durable: covers a PARKED child that returned already and owns
    only a background run, and a RESUMED one that `_BG_POOL` never indexed).
    A parked child is invisible to every registry, so the RAM walk alone left the most expensive case
    — a stop aimed at it reached nothing and the gateway later woke it into a full billable turn.

    ``gateway`` is optional and, when given, buys the fourth effect: the ONE bounded, local-tools-only
    hand-back turn (SOFT-3118), so a child torn down from the UI still reports what it had instead of
    stranding it. One-shot per child by construction (``stop_registry.begin_winddown``), so a user
    pressing Stop twice cannot drive two teardown turns on one message list.

    ``live_children`` lets a caller pass a snapshot taken BEFORE it signalled anything. A child that
    reads its Event at its kernel loop head returns and unregisters itself, so a walk performed after
    ``ScigentAgent.interrupt`` has already fired misses exactly the child that reacted fastest — while it
    still owns whatever background runs it launched. ``None`` means "walk now", which is correct for a
    caller that has signalled nothing yet.

    Never raises: a stop button that can fail on a teardown fault is worse than one that stops what it
    can and logs the rest.
    """
    stopped: list[str] = _stop_fanout_descendants(parent_session_id)
    live = live_delegated_children(parent_session_id) if live_children is None else live_children
    for child_sid in live:
        try:
            # SOFT-3118: the claim goes OUTSIDE `stop_child_execution`, for the same reason it does in
            # `stop_delegation` — the IO abort inside it can make the child's run return, and the
            # watcher publishes the instant it does. `_winddown_delivery_claim` releases on every path
            # that does not end in a started thread (not signalled, no gateway, one-shot latch already
            # spent, thread start raised, teardown fault), so this door cannot leave a claim behind
            # either. Nothing is claimed at all without a gateway: there would be no thread to publish.
            with _winddown_delivery_claim(
                child_sid, _read_winddown_delivery(child_sid) if gateway is not None else None
            ) as claim:
                outcome = stop_child_execution(child_sid)
                if outcome.signalled:
                    stopped.append(child_sid)
                    if gateway is not None and _schedule_winddown(child_sid, gateway):
                        claim.hand_to_winddown()
        except Exception:  # noqa: BLE001 — one child's teardown fault must not strand its siblings
            logger.warning("child teardown failed for %s during an interrupt", child_sid, exc_info=True)
    # SOFT-3152: and now the population the live walk CANNOT see. A parked child owns no Event, so
    # `stop_child_execution` reports `signalled=False` for it — but its two effects that matter here
    # (cancel its local-script runs, write the durable marker the wake path consults) both landed, so it
    # counts as stopped. Reporting otherwise would recreate the "a stop that reached nothing reads as
    # success" inversion, inverted.
    #
    # NO wind-down for a parked child, deliberately: the hand-back is an LLM turn, and driving one
    # here is exactly the billable turn the durable marker exists to prevent. Its work is already
    # unreachable — it returned before parking — so there is nothing a hand-back could salvage.
    try:
        lineage = delegated_descendant_states(parent_session_id)
    except Exception:  # noqa: BLE001 — "never raises" is a CONTRACT: gateway.interrupt is a UI button,
        # and an exception here 500s the Stop press instead of stopping what it can.
        logger.warning("could not enumerate delegated descendants of %s", parent_session_id, exc_info=True)
        lineage = {}
    # A RESUMED child is live but absent from `_BG_POOL`, so the RAM walk above missed it while its
    # stream is already fenced. Tear it down like any other live child — hand-back included, because
    # unlike a parked child it IS mid-run and has partial work worth salvaging.
    for child_sid in (sid for sid in lineage if sid not in stopped and stop_registry.is_live(sid)):
        try:
            with _winddown_delivery_claim(
                child_sid, _read_winddown_delivery(child_sid) if gateway is not None else None
            ) as claim:
                if stop_child_execution(child_sid).signalled:
                    stopped.append(child_sid)
                    if gateway is not None and _schedule_winddown(child_sid, gateway):
                        claim.hand_to_winddown()
        except Exception:  # noqa: BLE001 — one child's teardown fault must not strand its siblings
            logger.warning("resumed-child teardown failed for %s during an interrupt", child_sid, exc_info=True)
    parked = [sid for sid, status in lineage.items() if status in _PENDING_STATUSES]
    for child_sid in parked:
        if child_sid in stopped:
            continue  # raced from parked into a live resume between the two walks
        try:
            # Deliberately NO delivery claim here: no wind-down is scheduled for a parked child (see
            # above), and a claim with no thread behind it would suppress its ONE terminal event
            # forever — the hung host this whole mechanism is guarding against.
            stop_child_execution(child_sid)
            stopped.append(child_sid)
        except Exception:  # noqa: BLE001 — one child's teardown fault must not strand its siblings
            logger.warning("parked-child teardown failed for %s during an interrupt", child_sid, exc_info=True)
    if stopped:
        logger.info("interrupt of %s tore down %d live delegated child(ren)", parent_session_id, len(stopped))
    return stopped


def _stop_fanout_child(supervisor: Any, db: Any, row: Mapping[str, Any], child_session_id: str) -> dict[str, Any]:
    """``stop_delegation`` for a live fan-out / in-host child (WAVE2 §5.D "Stop").

    Durable marker first (the same ``stop_requested_at`` a legacy stop writes), then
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
        "resumable": False,
        "note": (
            "stop sent to the child's fan-out process; it is NOT stopped until its row turns terminal "
            "(exit_reason fanout_stopped). Its partial work stays readable via get_delegation_result."
            if requested
            else "the fan-out process no longer holds this child; nothing was signalled."
        ),
    }


def _stop_fanout_descendants(parent_session_id: str) -> list[str]:
    """The fan-out half of :func:`stop_delegated_descendants`: ``stop_task`` every live B and in-host
    child of this host (``FanoutSupervisor.stop_host``). Returns the child ids asked to stop. No-op
    (``[]``) when no supervisor was ever created. Never raises."""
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


def _is_non_heavy_tool(name: str, spec: Any, registry: Any) -> bool:
    """Whether ``name`` is safe to leave on the table during a wind-down turn (SOFT-3118).

    Derived from the tool's OWN manifest metadata — ``compute_class == "local"`` — never from a denylist maintained here. A denylist is wrong twice: it
    goes stale the moment a heavy tool is added (and the failure mode is a child submitting a job
    during its own teardown), and it would duplicate a classification the manifests already own and
    the registry already validates.

    A tool with no manifest is a kernel builtin or a hand-built spec; there the ``ToolSpec``'s own
    ``compute_class`` is the only declaration in existence, so that field alone decides. (Known
    residual, deliberate: a *local* general-purpose tool can still reach remote compute by other
    means — a shell, say. Closing that needs a capability narrowing, not a bigger list of names.)
    """
    manifest = None
    try:
        manifest = registry.get(name)
    except Exception:  # noqa: BLE001 — a registry miss must not decide the filter by crashing
        logger.debug("stop_delegation: manifest lookup failed for tool %r", name, exc_info=True)
    if manifest is not None:
        return (getattr(manifest, "compute_class", "local") or "local") == "local"
    return (getattr(spec, "compute_class", "local") or "local") == "local"


def _restrict_child_to_non_heavy_tools(child: Any) -> tuple[list[str], list[str], Callable[[], None]]:
    """Withdraw every heavy tool from ``child`` for its wind-down turn.

    Returns ``(kept, dropped, restore)``. ``restore`` puts the child back exactly as it was — the
    object is LRU-resident and may be served warm again (a background wake, a resume), and a
    permanently narrowed agent would be a silent capability loss well outside this turn.

    Narrows THREE things, because advertisement alone is not containment:
    ``tools`` / ``_tools_by_name`` (what the model is offered) and the manifest's ``tool_reachable``
    (what ``request_tool`` can pull IN). Leaving the third is how a child asks for the heavy tool by
    name and gets it — the same lesson ``_bounded_persona_manifest`` records one screen up.
    """
    from scigent.tools.registry import get_tools_registry

    registry = get_tools_registry()
    original_tools = list(getattr(child, "tools", None) or [])
    original_by_name = dict(getattr(child, "_tools_by_name", None) or {})
    original_manifest = getattr(child, "_agent_manifest", None)

    kept_specs = [t for t in original_tools if _is_non_heavy_tool(t.name, t, registry)]
    kept = [t.name for t in kept_specs]
    kept_names = set(kept)
    dropped = [t.name for t in original_tools if t.name not in kept_names]

    def restore() -> None:
        child.tools = original_tools
        child._tools_by_name = original_by_name
        child._agent_manifest = original_manifest

    child.tools = kept_specs
    child._tools_by_name = {t.name: t for t in kept_specs}
    if original_manifest is not None:
        reachable = list(getattr(original_manifest, "tool_reachable", None) or [])
        if reachable == ["*"]:
            reachable = [m.name for m in registry.list_all()]
        child._agent_manifest = original_manifest.model_copy(
            update={
                "tool_reachable": [n for n in reachable if _is_non_heavy_tool(n, original_by_name.get(n), registry)]
            }
        )
    return kept, dropped, restore


def _await_child_settled(child_session_id: str, *, timeout_s: float | None = None) -> bool:
    """Block until the child's own run has returned (it left ``stop_registry``), bounded.

    False means it never did inside the budget — a child wedged in un-interruptible C code, which is
    exactly the remainder the cooperative stop cannot reach. The caller must then NOT drive a turn:
    a second ``run_conversation`` on an agent still inside one interleaves two turns on one message
    list, and would corrupt the very transcript the wind-down exists to salvage.

    ``timeout_s=None`` resolves the module default at CALL time (not as a parameter default), so a
    test can shrink the wait by patching the constant instead of waiting three real minutes.
    """
    deadline = time.monotonic() + (_WINDDOWN_SETTLE_WAIT_S if timeout_s is None else timeout_s)
    while stop_registry.is_live(child_session_id):
        if time.monotonic() >= deadline:
            return False
        time.sleep(_WINDDOWN_POLL_S)
    return True


def _run_winddown_turn(child_session_id: str, gateway: Any) -> None:
    """Drive the ONE bounded, non-heavy-tools-only hand-back turn (SOFT-3118). Never raises.

    Runs on its own thread: it must wait for the cooperative stop to land, and the host's stop call
    cannot block for that (the child may be inside a tool call bounded only by
    ``tool_dispatch_timeout_s``). Everything it touches on the child is restored in a ``finally``,
    and ``finish_winddown`` always runs, so a failure here can never leave a child permanently
    reported as ``winding_down``.

    Deliberately does NOT re-point the child's activity emitter at the host turn. The retained object
    still carries the SOFT-3071 stop fence, closed over the Event this stop set, so the teardown turn
    is silent in the parent's transcript — a stopped child must not resume painting there. The web
    child's holder has already been retired before this turn starts (SOFT-3225), so this path promises no live
    child-session SSE delivery. The hand-back remains durable transcript state and becomes visible
    through transcript reload or ``get_delegation_result``.

    **Delivery.** When ``stop_delegation`` handed this child's terminal ``ChildFinishedEvent`` to this
    rail (``_WINDDOWN_DELIVERY``), the ``finally`` publishes it — on every path, because a rail that
    publishes on some paths only is a host waiting forever on the others. Two paths DECLINE instead,
    and declining is a hand-BACK (the watcher's withheld emit is replayed), never a silent drop:

    * the settle timeout, where the child is wedged AND STILL RUNNING. Its row is still ``active`` and
      its transcript empty, so publishing here would announce a ``terminal: false / resumable`` child
      that ``resume_delegation`` will refuse (its gate wants ``status == "interrupted"`` exactly) —
      and the retained claim would then suppress the watcher's emit when the child finally DOES return
      with a real result, destroying it. One true event, late, beats one false event now.
    * a child whose durable row already classifies as a CLEAN COMPLETION, i.e. it finished honestly in
      the window between the IO abort and the settle wait. There is nothing to wind down, and the
      watcher is holding the real deliverable — whereas this rail would publish the teardown blurb,
      because ``_final_assistant_text`` returns the LAST assistant message and the hand-back turn
      appends one.
    """
    deliver = True
    try:
        if not _await_child_settled(child_session_id):
            logger.warning(
                "stop_delegation: child %s never returned from its run within %.2fs; skipping the "
                "wind-down turn rather than driving a second turn on a live agent — and giving its "
                "terminal delivery back, because it is still running and still owns a real result",
                child_session_id,
                _WINDDOWN_SETTLE_WAIT_S,
            )
            deliver = False
            return

        # The child's own run may have settled as a retrievable partial after the cancellation was
        # requested (notably when its governing brief was superseded). Read that durable outcome only
        # after settlement and fail closed on a missing/faulting row: a second turn could overwrite the
        # one-shot hand-back this teardown exists to recover.
        try:
            from scigent.state.db import get_state_db

            child_row = get_state_db().get_session(child_session_id)
        except Exception:  # noqa: BLE001 — uncertain outcome grants no re-drive authority
            logger.warning(
                "stop_delegation: child %s outcome unreadable; skipping wind-down turn",
                child_session_id,
                exc_info=True,
            )
            return
        if child_row is None:
            logger.warning(
                "stop_delegation: child %s outcome missing; skipping wind-down turn",
                child_session_id,
            )
            return
        row_reason = str(child_row.get("exit_reason") or "") or None
        if _durable_clean_finish(child_row):
            # The child's own run FINISHED cleanly in the window between the IO abort and the settle
            # wait — a real race, not a rarity, because the abort lands mid-stream and the turn tail
            # can still complete. There is nothing left to wind down, and the watcher is holding the
            # actual deliverable, so this rail both skips the turn AND gives delivery back. Driving
            # the turn would append a teardown blurb that `_final_assistant_text` would then publish
            # AS the result, over the real one. Guarded on a non-None reason because
            # Both facts are required: resume deliberately retains reconciliation reasons such as
            # `gateway_process_lost` while the durable status remains `interrupted`, and the exit
            # classifier's permissive fallback must not turn that active generation into a finish.
            logger.info(
                "stop_delegation: child %s finished cleanly (%s) before its wind-down could start; "
                "skipping the turn and leaving its terminal delivery with the watcher",
                child_session_id,
                row_reason,
            )
            deliver = False
            return
        partial = partial_result_descriptor(child_row.get("exit_reason"), child_session_id)
        if partial is not None and partial.get("retrievable"):
            # A governance supersession: the child's row already carries a durable, RETRIEVABLE stop
            # reason, so a second turn could overwrite the one-shot outcome. Delivery is still ours —
            # the watcher's emit was withheld — and `_publish_winddown_handback` keeps that reason
            # verbatim rather than restating it as a plain user stop.
            logger.info(
                "stop_delegation: child %s already has a retrievable partial result; skipping wind-down turn",
                child_session_id,
            )
            return

        from scigent.gateway.runner import GatewayContext

        with claim_session_run(child_session_id):
            child = gateway.get_or_create_agent(GatewayContext(session_id=child_session_id))
            original_cancel = getattr(child, "_cancel_event", None)
            original_cap = getattr(child, "_child_iteration_cap", None)
            original_child_deadline = getattr(child, "_child_deadline", None)
            original_tree_deadline = getattr(child, "_tree_deadline", None)
            _kept, dropped, restore = _restrict_child_to_non_heavy_tools(child)
            try:
                # The Event that stopped this child is SET; leaving it in place would abort the wind-down
                # at its first loop head, which is the whole turn. Replaced by a FRESH unset Event rather
                # than None so the object keeps the shape every other code path expects. It is
                # deliberately NOT registered in `stop_registry`: the teardown is not itself stoppable
                # (it is already bounded to a few iterations and a wall clock), and a second stop must
                # not be able to cut the child off mid-report.
                child._cancel_event = threading.Event()
                child._child_iteration_cap = _WINDDOWN_ITERATION_CAP
                # Through the SOFT-2644 helper, on a SHORT explicit budget. A retained child's deadlines
                # are already in the past, so without a re-arm the turn exits `wall_clock_timeout` at the
                # loop head having produced nothing; with the config'd delegation budget it would be
                # re-armed to 3600s, which is not a bound on a teardown.
                rearm_delegation_seatbelts(child, budget_s=_WINDDOWN_DEADLINE_S)
                logger.info(
                    "stop_delegation: winding down child %s (%d heavy tools withdrawn)",
                    child_session_id,
                    len(dropped),
                )
                child.run_conversation(
                    _WINDDOWN_NUDGE,
                    origin="composed",
                    human_present_to_answer=True,
                    user_message_authorized=False,
                )
            finally:
                restore()
                # DL-2: the wind-down's bounded turn is over; drop the watchdog its re-arm started
                # before the (past) original deadlines are restored.
                _cancel_deadline_watchdog(child_session_id)
                child._cancel_event = original_cancel
                child._child_iteration_cap = original_cap
                child._child_deadline = original_child_deadline
                child._tree_deadline = original_tree_deadline
    except SessionRunBusyError:
        logger.info("stop_delegation: child %s wind-down refused: child_busy", child_session_id)
        deliver = False
    except Exception:  # noqa: BLE001 — a teardown that raises must not take the daemon thread with it
        logger.warning("stop_delegation: wind-down turn failed for %s", child_session_id, exc_info=True)
    finally:
        # ALWAYS: the `winding_down` claim is what keeps `stop_state` from saying "stopped", so a
        # missed clear here would freeze a finished child mid-state forever.
        stop_registry.finish_winddown(child_session_id)
        # ...and ALWAYS resolve the delivery, one way or the other. Every `return` above is inside the
        # `try`, so the settle-timeout, clean-finish and already-classified-partial paths all land
        # here — and a rail that neither publishes nor hands back is a host waiting forever, since
        # `_emit_child_finished` has already declined to publish for this child.
        if deliver:
            _publish_winddown_handback(child_session_id)
        else:
            _hand_delivery_back(child_session_id)


def _publish_winddown_handback(child_session_id: str) -> None:
    """Publish the terminal ``ChildFinishedEvent`` the background watcher withheld (SOFT-3118). Never raises.

    The delivery half of the wind-down. The watcher's `finally` fires the moment the child's aborted
    run returns — strictly BEFORE this turn is allowed to start (it waits for the child to leave
    `stop_registry`) — so publishing there narrated a contentless "FAILED — StreamAborted: …" and the
    real hand-back, produced seconds later on the retained warm agent, reached nobody. The event now
    belongs to whoever actually has the result, which is this thread.

    **Addressing never depends on this function's own DB read.** ``parent_session_id``, ``persona`` and
    the background handle travel with the claim (:class:`_WinddownDelivery`), captured in
    ``stop_delegation`` from a row it had already read, BEFORE anything could abort the child. Re-deriving
    them here inside a degrading ``except`` is what produced the "no parent -> return, publish nothing"
    hole: the watcher had already declined, so the host got ZERO terminal events. Only the CONTENT is
    read here, and only the content degrades.

    ``cost_usd`` is 0.0 on purpose: the watcher's finally still ran, so a fan-out child's spend was
    already rolled up there (`_log_child_cost_rollup` precedes the emit and is not suppressed).
    Repeating it here would double-book it on a spend control.
    """
    owner = _winddown_delivery_owner(child_session_id)
    if owner is None:
        # This rail never took delivery (an unaddressable row, a headless
        # caller) — or it has already been handed back. The watcher's emit was never withheld, so
        # publishing here would be the SECOND terminal event, not the first.
        logger.debug("stop_delegation: %s belongs to the watcher — no wind-down delivery", child_session_id)
        return
    handback = ""
    row_reason: str | None = None
    row: Mapping[str, Any] = {}
    try:
        from scigent.state.db import get_state_db

        db = get_state_db()
        row = db.get_session(child_session_id) or {}
        row_reason = str(row.get("exit_reason") or "") or None
        handback = _child_partial_text(db, child_session_id)
    except Exception:  # noqa: BLE001 — a read fault degrades the CONTENT, never the delivery
        logger.warning("stop_delegation: could not read %s for its hand-back delivery", child_session_id, exc_info=True)
    if _durable_clean_finish(row):
        # The clean-finish race, caught a second time: the row can be stamped between the pre-turn
        # read in `_run_winddown_turn` and this one (the background rail's reap-stamp runs AFTER it
        # deregisters the child, so it lands on the far side of the settle wait). Same verdict as
        # there — hand the delivery back so the watcher publishes the real result, rather than
        # relabelling a completion as a stop or shipping the teardown blurb as the deliverable.
        logger.info(
            "stop_delegation: %s was stamped a clean finish (%s) after its wind-down started; "
            "handing its terminal delivery back to the watcher",
            child_session_id,
            row_reason,
        )
        _hand_delivery_back(child_session_id)
        return
    # A durable stop reason (a governance supersession, a cancel the kernel already stamped) is kept
    # verbatim — it is more specific than this rail's own, and `_background_summary` renders its
    # retrieval route. Anything else becomes the plain user stop.
    stop_reason = (
        row_reason
        if row_reason is not None
        and (is_stopped_exit_reason(row_reason) or partial_result_descriptor(row_reason, child_session_id))
        else _STOP_EXIT_REASON
    )
    result = {
        "ok": False,
        "child_session_id": child_session_id,
        "persona": owner.persona,
        "text": handback,
        "status": _INTERRUPTED_STATUS,
        "resumable": True,
        "exit_reason": stop_reason,
        "cost_usd": 0.0,
    }
    _emit_child_finished(
        task_id=owner.task_id,
        parent_session_id=owner.parent_session_id,
        persona=owner.persona,
        result=result,
        winddown_delivery=True,
    )
    _mark_winddown_delivery_published(child_session_id)


def _schedule_winddown(child_session_id: str, gateway: Any) -> bool:
    """Start the child's wind-down turn on a daemon thread. True iff THIS call started it.

    The one-shot guarantee lives in ``stop_registry.begin_winddown`` (a locked test-and-set), not
    here, so two concurrent stops on one child cannot both launch a thread.

    Deliberately does NOT touch ``_WINDDOWN_DELIVERY``. The claim has to be taken long before this —
    before ``stop_child_execution`` aborts the child's IO — so the caller's
    :func:`_winddown_delivery_claim` block owns it, and this function's return value is what tells that
    block whether a thread now exists to publish. Claiming here as well would give one child's delivery
    two owners, and the two `return False` paths below would each have to guess whether to release.
    """
    if not stop_registry.begin_winddown(child_session_id):
        return False
    generation = _winddown_current_generation(child_session_id)

    def _run_generation() -> None:
        token = _WINDDOWN_THREAD_GENERATION.set(generation)
        try:
            _run_winddown_turn(child_session_id, gateway)
        finally:
            _WINDDOWN_THREAD_GENERATION.reset(token)

    try:
        threading.Thread(
            target=_run_generation,
            name=f"scigent-winddown-{child_session_id[:12]}",
            daemon=True,
        ).start()
    except Exception:  # noqa: BLE001 — a thread that never started is not winding down
        logger.warning("stop_delegation: could not start wind-down thread for %s", child_session_id, exc_info=True)
        stop_registry.finish_winddown(child_session_id)
        return False
    return True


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


@bio_tool()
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
       rest of an in-flight tool batch, and the child's registered local-script runs are cancelled. CPython cannot kill in-process compute, so this remains
       cooperative at the current call boundary.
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
    parent_ctx = _resolve_parent_context()
    if not parent_ctx:
        return {
            "ok": False,
            "error": "no_parent_context",
            "hint": "stop_delegation must be invoked from inside a ScigentAgent conversation.",
        }
    host_session_id = str(parent_ctx["parent_session_id"])
    child_session_id = str(child_session_id or "")
    if not child_session_id or child_session_id == host_session_id:
        # Never let a host stop itself through the delegation door.
        return {
            "ok": False,
            "error": "not_your_delegation",
            "hint": "Pass the child_session_id of a sub-task you delegated this session.",
        }

    from scigent.state.db import get_state_db

    db = get_state_db()
    row = db.get_session(child_session_id)
    if row is None:
        return {"ok": False, "error": "unknown_session", "child_session_id": child_session_id}
    # Same lineage guard as get_delegation_result: only a descendant of THIS host is stoppable, so a
    # host can never reach into an unrelated session.
    if not _is_delegation_descendant(db, child_session_id, host_session_id):
        return {
            "ok": False,
            "error": "not_your_delegation",
            "child_session_id": child_session_id,
            "hint": "That session is not a delegation under your current session.",
        }

    # Wave 2: a live fan-out / in-host child is stopped through its process (`stop_task`, no wind-down
    # turn, plan Q-4). `_is_fanout_row` is a pure read of the row already in hand, so a wave-1 row never
    # reaches the supervisor probe.
    if _is_fanout_row(row):
        fanout_supervisor = _fanout_supervisor_owning(child_session_id)
        if fanout_supervisor is not None:
            return _stop_fanout_child(fanout_supervisor, db, row, child_session_id)

    status = row.get("status") or "active"
    # SOFT-3118, FIRST — before the terminal check, deliberately. By the time a wind-down turn is
    # running, the child's row has usually ALREADY been stamped terminal by its own run's tail, so a
    # second stop that consulted the row first would answer "already finished — nothing was running
    # to stop" about a child that is executing a turn right now. That is the exact false-"stopped"
    # this tool exists to prevent, re-introduced through the new door.
    if stop_registry.winding_down(child_session_id):
        return {
            "ok": True,
            "child_session_id": child_session_id,
            "stop_requested": True,
            "stopped": False,
            "state": "winding_down",
            "status": status,
            "text": _child_partial_text(db, child_session_id),
            "resumable": status == _INTERRUPTED_STATUS,
            "note": (
                "already stopping: this child's one bounded wind-down turn is running now, so it is "
                "NOT stopped yet. Its runs were already cancelled by the first stop and no second "
                "wind-down is started. Poll get_delegation_result to read its hand-back."
            ),
        }

    # Deliberately NOT `terminal_status()`: that helper buckets an *exit_reason*, not a status, and is
    # permissive by design — it maps the unrecognised value "active" to "completed", which would report
    # a RUNNING child as stopped.
    #
    # Nor is "not active" the same as finished, which an earlier version of this line got wrong. THREE
    # non-active statuses are still live-or-resumable, and claiming "already finished" for any of them
    # is precisely the false-"stopped" this tool exists to eliminate:
    #   * `awaiting_background` — PARKED. The gateway re-drives it with a full agent turn on the wake
    #     path and only stamps it terminal afterwards, so the child is about to spend money.
    #   * `interrupted` — RESUMABLE, and `resume_delegation` does not clear the status for the
    #     duration of the resumed run, so a child running RIGHT NOW reads as interrupted.
    #   * `awaiting_parent_approval` — the SOFT-2538 park, same shape as the background-run one.
    # `get_delegation_result` already carves `interrupted` out of `ready` for the same reason.
    non_terminal = {"active", *_PENDING_STATUSES, _INTERRUPTED_STATUS, "awaiting_parent_approval"}
    already_terminal = status not in non_terminal

    gateway = parent_ctx.get("gateway")
    # SOFT-3118 delivery ownership, and it has to be taken HERE — before `stop_child_execution` aborts
    # the child's in-flight model IO, which is the one thing in this function that can make the child's
    # run return. Claiming it after that abort (where it used to live, ~60 lines and a Postgres
    # transcript read further down) leaves a window in which the child returns, its watcher's finally
    # finds the latch unset and publishes "FAILED — StreamAborted: …", and the wind-down then publishes
    # a second, contradictory "STOPPED before finishing". A reviewer drove exactly that pair.
    #
    # Narrowed to the case that can actually schedule a hand-back: no gateway, an already-terminal row
    # and a PARKED child all return below without one, so claiming for them would only create release
    # obligations with no upside. `_winddown_delivery_address` declines for an unaddressable child
    # (see there). Everything else is released by the `with` block.
    claim_eligible = gateway is not None and not already_terminal and not _is_parked(status)
    with _winddown_delivery_claim(
        child_session_id, _winddown_delivery_address(row, child_session_id) if claim_eligible else None
    ) as claim:
        # SOFT-3118 steps 1-3, UNCONDITIONALLY — before the terminal/liveness branching below, and for
        # every status including a terminal one. A run submitted by a child that has since crashed, timed
        # out, or been reaped is precisely the run nobody is watching; gating the cancel on the child
        # still being alive would skip exactly the cases that cost money. Every effect is best-effort and
        # reports its own unavailability instead of failing the stop.
        #
        # SOFT-3152: the three effects now live in `stop_child_execution`, shared verbatim with
        # `gateway.interrupt` — they were inlined HERE, which is exactly why the UI's Stop button
        # performed none of them. `signalled` still means what it did: whether a LIVE child in this
        # process actually received the signal. That — not `stop_state` — decides the report, because
        # `stop_state` cannot tell "was live, now exited" from "never seen in this process", so trusting
        # it here would report an unreachable orphan as stopped, inventing a stop nobody performed.
        teardown = stop_child_execution(child_session_id)
        degraded = list(teardown.degraded)
        io_aborted = teardown.inflight_io_aborted
        signalled = teardown.signalled

        result: dict[str, Any] = {
            "ok": True,
            "child_session_id": child_session_id,
            "stop_requested": True,
            # "stopped" is claimed ONLY for a child whose run is genuinely over. A live child that has
            # merely been signalled is "stopping", never "stopped".
            "stopped": already_terminal,
            "state": "stopped" if already_terminal else stop_registry.stop_state(child_session_id),
            "status": status,
            # SOFT-3118: the whole point of the extension — the host gets the work back, not just a verdict.
            "text": _child_partial_text(db, child_session_id),
            "inflight_io_aborted": io_aborted,
            # Only an `interrupted` row is resumable (`resume_delegation`'s own gate). A cooperatively
            # cancelled child buckets `completed`, so its work is READ, not resumed — say which.
            "resumable": status == _INTERRUPTED_STATUS,
        }
        if degraded:
            # Named, not swallowed: a teardown effect that could not be attempted must be visible, or the
            # envelope claims a completeness it does not have.
            result["degraded"] = degraded

        if already_terminal:
            result["note"] = "already finished — nothing was running to stop"
            return result

        if not signalled:
            # Not live here and not terminal in the DB: an orphan from a previous gateway generation, or a
            # child whose thread died without stamping. Say so rather than implying a stop was delivered.
            result["stopped"] = False
            result["state"] = "unreachable"
            result["note"] = (
                "no running child with that id in this process, and its row is not terminal — it may be "
                "an orphan from an earlier gateway generation. Nothing was signalled."
            )
            return result

        # Step 4. PARKED children are exempt: the gateway holds them with no turn in flight, so there is
        # nothing to wind down and a hand-back turn would be one the stop invented.
        if _is_parked(status):
            result["note"] = (
                f"stop requested. This child is PARKED ({status}) — it has no turn running, so there is "
                "nothing to wind down; its stop is recorded and its cancel flag is set for "
                "the wake path. NOT stopped yet: poll check_delegations to see it settle."
            )
            return result

        if gateway is not None and _schedule_winddown(child_session_id, gateway):
            # FIRST in this branch, with nothing between it and `_schedule_winddown`'s True that could
            # raise: from here the wind-down thread owns the release, and the `with` block must not
            # take the claim back out from under it.
            claim.hand_to_winddown()
            # The child's own run has to return before the hand-back turn can start (two turns on one
            # message list would corrupt the transcript we are trying to salvage), so this is reported as
            # a state, not a result. `winding_down` outranks `stopping`: it says the cancel landed AND
            # that something is still running.
            result["state"] = "winding_down"
            result["stopped"] = False
            result["note"] = (
                "stop requested and the child is winding down: once its current work returns it gets ONE "
                "bounded turn, with heavy tools withdrawn, to report what it has. It is "
                "NOT stopped — do not tell the user it is. Poll get_delegation_result for the hand-back."
            )
            return result

        # No gateway (a headless/direct caller — the same dependency `resume_delegation` declares), or a
        # wind-down already ran for this child. Either way the cooperative signal is all that happened,
        # which is the pre-SOFT-3118 behaviour — so say exactly that instead of implying a hand-back.
        result["note"] = (
            "stop requested, NOT yet stopped. The interrupt is cooperative: the child honors it at its "
            "next loop iteration, so if it is inside a tool call it keeps running until that call returns "
            "(a tool batch is bounded by tool_dispatch_timeout_s). No wind-down turn was started"
            + (
                " (this child has already had one)."
                if gateway is not None
                else " (no gateway in this context), so its partial work will not be handed back."
            )
            + " Poll check_delegations or get_delegation_result to see it settle; do not report it as "
            "stopped until then."
        )
        return result


# The nudge that re-drives an interrupted child. Its rehydrated transcript already carries everything it
# did before the crash, so this is a bare "keep going", not a re-statement of the task (which would make
# it redo work). ``origin="composed"`` keeps it gated exactly like the original delegated run.
_RESUME_NUDGE = (
    "Resume your task. Your previous run was interrupted mid-work; the conversation above is everything "
    "you had done. Continue from where you left off and return your final, structured result — key "
    "findings, numbers, and any artifact paths. Do not restart work you have already completed."
)


def rearm_delegation_seatbelts(child: Any, *, reset_tree: bool = True, budget_s: float | None = None) -> None:
    """SOFT-2644: re-arm the h6 wall-clock seatbelts on a WARM delegate about to resume.

    A retained child object still holds ``_child_deadline`` / ``_tree_deadline`` from its first
    arming (spawn in :func:`_run_one_brief`, or a prior wake) — now in the past. An un-reset
    resume trips :meth:`ScigentAgent._delegation_stop` at the kernel loop head and exits
    ``turns_used=0 wall_clock_timeout`` before producing any turn. Every wake-resume path routes
    through this helper so the per-wake watchdog is **per-wake-cycle, never lifetime** — a parked
    delegate whose background run takes hours still gets a fresh
    ``config.delegate_child_timeout_s`` budget when the wake finally fires.

    Symmetric to the initial arming at the tail of ``_run_one_brief``. Never called on a host —
    callers gate on ``spawn_kind == 'delegate'``; the check is centralized there so this helper
    is the single call site the invariant test can grep for.

    ``reset_tree`` (SOFT-2707 WU-H4b): when False, the per-TREE deadline is preserved (only the
    per-child deadline is re-armed). The completion-review revise cycle re-drives the same warm
    child repeatedly WITHIN one delegation — re-granting the tree budget each round would uncap the
    whole subtree's wall-clock ceiling. The wake-resume paths keep the default (a genuinely new
    wake cycle IS a fresh tree budget).

    ``budget_s`` (SOFT-3118): re-arm to an EXPLICIT budget instead of the config'd delegation one, for
    a re-drive that must be much shorter than a delegation — the stop verb's wind-down turn, which is
    a teardown and not a continuation of the work. It is an argument to this helper rather than a
    bespoke assignment at the call site on purpose: the SOFT-2644 invariant (exactly two arming sites
    in ``scigent/``) exists so that every re-drive surface is visible here, and a teardown re-drive is
    exactly the kind of new surface it was written to catch. Both ceilings move together, and the
    tree one is set UNCONDITIONALLY — ``max_delegation_tree_s > 0`` asks whether the operator wants a
    tree ceiling at all, which is a different question from a teardown's own bound, and a retained
    child's stale (past) tree deadline would otherwise trip the loop head before the turn began.
    """
    config = child.config
    budget = float(config.delegate_child_timeout_s if budget_s is None else budget_s)
    child._child_deadline = time.monotonic() + budget  # type: ignore[attr-defined]
    if budget_s is not None:
        child._tree_deadline = child._child_deadline  # type: ignore[attr-defined]
    elif reset_tree and config.max_delegation_tree_s > 0:
        child._tree_deadline = time.monotonic() + float(config.max_delegation_tree_s)  # type: ignore[attr-defined]
    # DL-2: every re-drive (resume, wake, wind-down, completion revision) is a NEW turn of this child.
    # An inflight abort armed for the PREVIOUS turn (a stop or deadline that found no live stream)
    # must not kill it on its first model call, and the new deadlines must preempt it the same way
    # the initial run's do. Both best-effort.
    session_id = str(getattr(child, "session_id", "") or "")
    if session_id:
        try:
            from scigent.model import inflight

            inflight.disarm(session_id)
        except Exception:  # noqa: BLE001 — a stale arm is a degraded stop, never a failed re-drive
            logger.debug("rearm: could not disarm %s", session_id, exc_info=True)
    _arm_deadline_watchdog(child)


#: The child-stream rails a stop fences (SOFT-3152). CONTENT rails only — the beats that render as
#: "this delegate is working for you". Deliberately NOT `on_input_consumed` (a durable row id the web
#: forms its response group from; dropping it orphans the group rather than quieting it)
#: or `on_thinking_restart` (a control signal for a rail that is already fenced).
_STOP_FENCED_CHILD_RAILS = ("on_stream_delta", "on_thinking", "on_tool_progress")


def _stop_fenced_child_callbacks(child: Any, callbacks: Any) -> Any:
    """Fence a child's OWN session stream on its stop Event (SOFT-3152).

    The parent's transcript has been fenced since SOFT-3071 (``stop_registry.stop_fenced_emitter``);
    the child's own SSE stream never was, so the Agents panel kept painting text, thinking and tool
    cards for a child the user had just stopped. Before SOFT-3152 that display was HONEST and the
    fence would have been the lie — the UI stop performed no teardown at all, so the child really was
    still working. Now that the same stop cancels its local-script runs, cuts its model stream and latches
    the flag that breaks its tool batch, the remaining beats come from work that is being abandoned:
    results nothing will collect, from threads Python cannot kill (SOFT-1368). Rendering those as
    progress is what would mislead.

    The wrapper resolves the child's current cancel Event at emission time, never at bind time: the
    initial bind happens before ``_cancel_event`` is assigned, and replacing that Event can reopen
    the fence for a still-live callback binding. This callback-level property does not guarantee live
    web delivery after the child's holder has been released (SOFT-3225); a retired ``ChildStreams`` holder
    drops the frame. A child with no Event (headless, inline) is never fenced.
    """
    fenced: dict[str, Any] = {}
    for rail in _STOP_FENCED_CHILD_RAILS:
        original = getattr(callbacks, rail, None)
        if original is None:
            continue
        fenced[rail] = _fence_child_rail(child, original)
    return callbacks.model_copy(update=fenced) if fenced else callbacks


def _fence_child_rail(child: Any, original: Callable[..., Any]) -> Callable[..., Any]:
    """One fenced rail. Separate function so each closure binds its OWN ``original`` (a loop body
    would leave every rail calling the last one)."""

    def _gated(*args: Any, **kwargs: Any) -> None:
        stop_event = getattr(child, "_cancel_event", None)
        if stop_event is not None and stop_event.is_set():
            return
        original(*args, **kwargs)

    return _gated


def _bind_child_stream_callbacks(child: Any) -> None:
    """Install one fresh platform binding for an initial or accepted resumed child."""
    from scigent.delegation.child_streams import child_stream_callbacks, child_streams_enabled

    # Headless callers must not evaluate a new child attribute. In particular, keep this guard before
    # `session_id`, `_turn_id`, or `callbacks` access; several test doubles intentionally omit them.
    if not child_streams_enabled():
        return
    child_session_id = getattr(child, "session_id", None)
    if child_session_id is None:
        return
    try:
        highest_observed_turn_id = max(0, int(getattr(child, "_turn_id", 0) or 0))
        live_callbacks = child_stream_callbacks(
            child_session_id,
            initial_highest_observed_turn_id=highest_observed_turn_id,
        )
        if live_callbacks is not None:
            # SOFT-3152: fenced on the way in, so every binding surface (initial run, warm resume,
            # cold resume) inherits it from the one place that installs a child's callbacks.
            child.callbacks = _stop_fenced_child_callbacks(child, live_callbacks)
    except Exception:  # noqa: BLE001 — never let a display rail break a delegation
        logger.warning("child stream bind failed for %s; the child runs un-streamed", child_session_id)


def _resume_delegation_impl(child_session_id: str) -> dict[str, Any]:
    """Re-enter an ``interrupted`` delegated child and continue it from where it stopped (L3, SOFT-2139).

    The counterpart to the L2 interrupted-return: when a child raises mid-run (a transient model fault
    that outlived the L1 router retries, or any other escape), it is stamped non-terminal ``interrupted``
    and retained. This resumes it — WARM (the retained object, full in-memory transcript) or COLD (rebuilt
    from ``delegate_runtime`` + rehydrated transcript) via the gateway — re-arms its seatbelts (a warm
    object still carries the now-past deadlines that would otherwise trip instantly), and re-drives it with
    a bare "continue" nudge so it finishes on its accumulated context rather than restarting. Returns the
    child's final result on a clean finish; a fresh interrupted-return if it fails AGAIN (idempotently
    resumable). DIRECT-PARENT-ONLY: unlike :func:`get_delegation_result` (any ancestor host may READ a
    descendant's transcript), only the session that actually delegated this child may resume it —
    resuming re-runs the child, so that authority is strictly narrower than the read gate.
    """
    parent_ctx = _resolve_parent_context()
    if not parent_ctx:
        return {
            "ok": False,
            "error": "no_parent_context",
            "hint": "resume_delegation must be invoked from inside a ScigentAgent conversation.",
        }
    if (refused := _autonomy_refusal(parent_ctx)) is not None:
        return refused  # resuming re-runs a child: mode 0 allows no children at all
    host_session_id = str(parent_ctx["parent_session_id"])
    child_session_id = str(child_session_id or "")
    if not child_session_id or child_session_id == host_session_id:
        return {
            "ok": False,
            "error": "not_your_delegation",
            "hint": "Pass the child_session_id of a sub-task you delegated this session.",
        }

    from scigent.state.db import get_state_db

    db = get_state_db()
    row = db.get_session(child_session_id)
    if row is None:
        return {"ok": False, "error": "unknown_session", "child_session_id": child_session_id}
    # SECURITY: resume is DIRECT-PARENT-ONLY — strictly tighter than get_delegation_result's
    # any-ancestor read gate. Resuming RE-RUNS the child (spends tokens, mutates its transcript, can
    # fan out its own tools), so authority to do it belongs only to the session that actually delegated
    # it — not to every host up the lineage. A grandparent can READ a grandchild's partial work, but
    # only the grandchild's immediate parent may resume it (and that parent, if itself a child, calls
    # resume_delegation on its own child in turn). The check is exact: a 'delegate' edge whose parent IS
    # the current host — no up-walk, so an ancestor never qualifies.
    if row.get("spawn_kind") != "delegate" or row.get("parent_session_id") != host_session_id:
        return {
            "ok": False,
            "error": "not_your_delegation",
            "child_session_id": child_session_id,
            "hint": "Only the DIRECT parent that delegated this child can resume it.",
        }
    if _is_fanout_row(row):
        # Wave 2 (WAVE2 §8 OQ-4): a fan-out / in-host child ran as a Claude Code subagent and has no
        # kernel transcript to continue until Phase 5.4. Its partial work is readable; re-delegate.
        return {
            "ok": False,
            "error": _RESUME_NOT_SUPPORTED_FOR_FANOUT,
            "child_session_id": child_session_id,
            "status": row.get("status") or "active",
            "hint": (
                "This child ran inside a fan-out process and cannot be resumed yet. Read its partial "
                "work with get_delegation_result and delegate the remainder as a new task."
            ),
        }
    status = row.get("status") or "active"
    from scigent.runtime import park as _park

    if status != _INTERRUPTED_STATUS and not _park.is_parked_status(status):
        return {
            "ok": False,
            "error": "not_resumable",
            "child_session_id": child_session_id,
            "status": status,
            "hint": (
                f"Only an interrupted or parked child can be resumed; this one is {status!r}. "
                "Use get_delegation_result to read a finished (or still-running) child."
            ),
        }
    if (refused := _depth.capacity_refusal()) is not None:
        # Throttling plan B/A: resuming re-runs a child, so it is admitted like a new one.
        return {**refused, "child_session_id": child_session_id, "status": status}

    # Structural checks finish HERE: a resume with no gateway cannot happen at all.
    gateway = parent_ctx.get("gateway")
    if gateway is None:
        return {
            "ok": False,
            "error": "no_gateway",
            "child_session_id": child_session_id,
            "hint": "Resume needs the running gateway, which is unavailable in this context.",
        }

    try:
        with claim_session_run(child_session_id):
            try:
                return _resume_delegation_claimed(
                    parent_ctx=parent_ctx,
                    child_session_id=child_session_id,
                    gateway=gateway,
                    db=db,
                    row=row,
                )
            finally:
                # DL-2: the resumed run is over; drop the watchdog its re-arm started.
                _cancel_deadline_watchdog(child_session_id)
    except SessionRunBusyError:
        return {
            "ok": False,
            "error": "child_busy",
            "child_session_id": child_session_id,
            "hint": (
                "A model-driven run is already live for this child. "
                "Read it with get_delegation_result and retry only after that run exits."
            ),
        }


def _resume_delegation_claimed(
    *,
    parent_ctx: dict[str, Any],
    child_session_id: str,
    gateway: Any,
    db: Any,
    row: dict[str, Any],
) -> dict[str, Any]:
    """Run the mutable resume tail while the caller owns ``child_session_id``."""

    # Fetch the child WARM (retained object, full in-memory transcript) or COLD (rebuilt from
    # delegate_runtime + rehydrated transcript). GatewayContext imported lazily so this module never
    # imports the gateway at load time (the delegation import-cycle-free invariant).
    from scigent.gateway.runner import GatewayContext

    nudge = _RESUME_NUDGE
    from scigent.runtime import park as _park

    if _park.is_parked_status(row.get("status")):
        # Throttling plan B.3: the parent's resume is the user-side door for a parked child. A child
        # parked while its own background run is still going returns to waiting for it (the run's
        # completion wakes it as before); otherwise it is unparked and re-driven with its checkpoint.
        if _child_left_inflight_background_run(child_session_id):
            if _park.unpark(db, child_session_id):
                _stamp_child_pending(child_session_id)
            return {
                "ok": True,
                "resumed": True,
                "persona": row.get("active_agent_id") or "?",
                "child_session_id": child_session_id,
                "pending": True,
                "status": _PENDING_STATUS,
                "text": _PENDING_PARENT_TEXT,
                "exit_reason": "pending_background",
            }
        checkpoint = _park.latest_checkpoint(db, child_session_id)
        if not _park.unpark(db, child_session_id):
            return {
                "ok": False,
                "error": "not_resumable",
                "child_session_id": child_session_id,
                "status": (db.get_session(child_session_id) or {}).get("status"),
            }
        if checkpoint:
            nudge = f"{_RESUME_NUDGE}\n\n{checkpoint['title']}\n{checkpoint['detail']}"

    child = gateway.get_or_create_agent(GatewayContext(session_id=child_session_id))
    _bind_child_stream_callbacks(child)
    config = child.config

    # Re-arm the h6 seatbelts on a FRESH clock. A warm object still holds the deadlines from its first
    # run — now in the past — so an un-reset resume would trip the wall-clock guard on the first loop head
    # and immediately re-interrupt. Mirrors the arming block in ``_run_one_brief``. SOFT-2644 routes the
    # gateway's headless-wake path through the same helper so both resume surfaces stay symmetric.
    rearm_delegation_seatbelts(child)
    # SOFT-3152: clear the DURABLE stop marker, for exactly the reason the line below replaces a stale
    # cancel Event — a resume is a deliberate decision to run this child again, and it must not inherit
    # the previous run's refusal. Left set, the marker would let the resumed child run yet have every
    # later background wake refused, which is the same "stopped but looks alive" split this issue is
    # about, inverted. Best-effort: failing to clear must not block the resume itself.
    try:
        from scigent.state.db import get_state_db

        get_state_db().clear_session_stop_requested(child_session_id)
    except Exception:  # noqa: BLE001 — a marker that outlives its stop is recoverable; a failed resume is not
        logger.warning("resume_delegation: could not clear stop marker for %s", child_session_id, exc_info=True)
    # SOFT-3118 residual: and the RAM leg of the SAME marker. `stop_registry._REQUESTED` is a
    # never-cleared latch, deliberately — it must outlive the child's deregistration so a host can still
    # ask "did my stop land?". But `_stop_requested_on_record` reads it, so leaving it set across a
    # resume means a LATER, genuine crash of this child (a provider hangup nobody asked for) is stamped
    # `interrupted_by_user` and narrated "STOPPED before finishing" — the exact mislabel
    # `_handle_interrupted_child` refuses to infer from the exception type. Cleared for the same reason
    # the durable marker is: a resume is a deliberate decision to run this child again, and the run that
    # starts here inherits nothing from the one that was stopped.
    #
    # `forget` is the whole-child drop, which is what this is: it also re-opens `begin_winddown`, so a
    # stop aimed at the RESUMED run gets its own hand-back turn instead of being refused as "this child
    # has already had one". Called BEFORE the `register` below — after it, it would evict the live
    # binding this resume is about to install.
    #
    # Start delivery's fresh generation before exposing the resumed run in `stop_registry`. The old
    # watcher may die on either side of this line: if it has not crossed its published latch yet, it
    # keeps that old generation and is suppressed there; a new stop holds only the fresh generation.
    # No delivery lock is held while either watcher or wind-down publishes.
    _start_winddown_delivery_generation(child_session_id)
    stop_registry.forget(child_session_id)
    child._cancel_event = parent_ctx.get("cancel_event")  # type: ignore[attr-defined]
    # SOFT-3071 #3: a RESUMED child is stoppable too — same session id, fresh run — so index its
    # cancel Event under that id, and drop it again when this run returns. Without this the resume
    # window is a hole: the child is live and would honour a stop at its next loop head, but
    # `stop_delegation` reports `unreachable` and signals nothing. (The line above already replaces
    # any Event the warm object carried from its previous run, so a stale SET Event cannot stop the
    # resume at its first loop head.)
    if child._cancel_event is not None:  # type: ignore[attr-defined]
        stop_registry.register(child_session_id, child._cancel_event)  # type: ignore[attr-defined]
        # SOFT-3152: and the object behind that Event, so a stop during the resumed run breaks its
        # tool batch instead of only being noticed at the next loop head.
        stop_registry.bind_agent(child_session_id, child)
    child._activity_emitter = current_activity_emitter()  # type: ignore[attr-defined]
    if not getattr(config, "mute_delegated_children", False):
        child._inherited_trace_id, child._delegation_parent_span_id = current_trace_context()  # type: ignore[attr-defined]
    child._gateway = gateway  # type: ignore[attr-defined]  # so a nested delegate from the resumed child can retain

    persona = row.get("active_agent_id") or "?"
    _enter()
    try:
        try:
            result = child.run_conversation(
                nudge,
                origin="composed",
                human_present_to_answer=True,
                user_message_authorized=False,
            )
        finally:
            # SOFT-3071 #3: the resumed run is what made this session stoppable again; drop the
            # index when it ends, including on a crash, so nothing claims a live child forever.
            stop_registry.unregister(child_session_id)
    except SessionRunBusyError:
        raise
    except Exception as exc:  # noqa: BLE001 — a re-failure is just another interrupt: stay resumable
        # DL-2: unless it was the deadline watchdog that cut the resumed turn — then it is a timeout.
        return _deadline_outcome(_handle_interrupted_child(child, exc, persona=persona, gateway=gateway), exc)
    finally:
        # SOFT-3116: end this round's response group on the child's SSE stream so its
        # per-turn replay buffer (if the publisher keeps one) clears now, symmetric with `_run_one_brief`'s finally.
        try:
            child_sid = getattr(child, "session_id", None)
            if child_sid is not None:
                from scigent.delegation.child_streams import close_child_stream_round

                close_child_stream_round(child_sid, through_turn_id=getattr(child, "_turn_id", None))
        finally:
            _exit()

    # SOFT-2707 coverage gap (intentional, documented): unlike _run_one_brief's clean-finish path,
    # resume_delegation does NOT run _run_completion_review on a cleanly-finished resumed child. A
    # resumed heavy-persona deliverable therefore ships un-reviewed. Wiring the hook here (which would
    # need the parent-turn attendedness + the same pending-first ordering) is deferred to a follow-up.
    # Same terminal bookkeeping as _run_one_brief's clean-finish tail: a resumed child that SUBMITTED a
    # long-running background run is parked (pending), not stamped terminal; otherwise stamp its outcome.
    resumed_pending = _stamp_and_retain_after_run(child, result, gateway)

    if resumed_pending:
        pending_result = {
            "ok": True,
            "resumed": True,
            "persona": persona,
            "child_session_id": result.session_id,
            "pending": True,
            "status": _PENDING_STATUS,
            "text": _PENDING_PARENT_TEXT,
            "exit_reason": "pending_background",
        }
        return pending_result
    resumed_result = {
        "ok": classify_exit(result.exit_reason).delivered_ok,
        "resumed": True,
        "persona": persona,
        "child_session_id": result.session_id,
        "text": result.text,
        "tool_calls": result.tool_calls,
        "iterations_used": result.iterations_used,
        "cost_usd": result.cost_usd,
        "exit_reason": result.exit_reason,
        "artifact_manifest": _artifact_manifest_for_child(db, result.session_id),
        **_stopped_result_metadata(result.exit_reason, result.session_id),
        **_paused_result_metadata(result.session_id),
    }
    return resumed_result


@bio_tool()
@_redact_public_delegation_costs
def resume_delegation(child_session_id: str) -> dict[str, Any]:
    """Public tool wrapper for the claimed resume implementation."""
    return _resume_delegation_impl(child_session_id)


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
    # code-dev plan I6: a child attached itself lazily (``assembly._ensure_attached``) on its first
    # code-dev tool call, so its end is where that hold on the daemon group is dropped. Idempotent and
    # never raises; a resumed child re-attaches lazily the same way.
    from scigent.code_dev import integration as code_dev_integration

    code_dev_integration.detach(session_id)


def _child_parked_status(session_id: str | None) -> str | None:
    """The ``paused_*`` status the child's row holds, else ``None``.

    Throttling plan B.3: a park writes ``paused_*`` BEFORE it interrupts, so the interrupted run's
    unwind must not stamp over it (a terminal outcome would make the parked child unresumable, and a
    pending / interrupted stamp would hide the park). Every spawn-side stamp consults this first. A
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
    outcome is not stamped and the child stays resumable (``resume_delegation``)."""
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


# A (pending-delegate lifecycle): the non-terminal session status a delegate carries while its
# submitted background run is still running (parked for the gateway's wake). Kept out of
# ``terminal_status``'s vocabulary on purpose. end_session preserves it across an eviction.
_PENDING_STATUS = "awaiting_background"
_PENDING_STATUSES = frozenset({_PENDING_STATUS})
# The status-only text the parent sees for a pending child — deliberately carries NO run_id and none
# of the child's raw submit narration (which would). The real result folds in later.
_PENDING_PARENT_TEXT = (
    "The delegated worker started a long-running background run and is waiting on its results. "
    "Its findings will be delivered automatically once the run completes."
)


def _child_left_inflight_background_run(session_id: str | None) -> bool:
    """True iff the child left local background work requiring a later wake."""
    if not session_id:
        return False
    try:
        from scigent.state.db import get_state_db

        return get_state_db().has_inflight_background_run(session_id)
    except Exception:  # noqa: BLE001 — best-effort; fall back to the terminal path
        return False


def _stamp_child_pending(session_id: str | None) -> None:
    """A (pending-delegate): mark the child ``awaiting_background`` (non-terminal, no ended_at) so the
    gateway reawakens it when its job finishes. Never raises — best-effort, mirrors _stamp_child_outcome."""
    if not session_id or _child_parked_status(session_id) is not None:
        return  # a parked child keeps its park (resume re-derives the pending state)
    try:
        from scigent.state.db import get_state_db

        get_state_db().set_session_status(session_id, _PENDING_STATUS)
    except Exception:  # noqa: BLE001 — best-effort
        pass


def _retain_child_after_run(child: Any, gateway: Any) -> None:
    if gateway is not None:
        try:
            gateway.retain_completed_delegate(child)
        except Exception:  # noqa: BLE001 — cache retention must never break a delegation
            pass


def _stamp_and_retain_after_run(
    child: Any,
    result: Any,
    gateway: Any,
    *,
    defer_terminal_outcome: bool = False,
) -> bool:
    """Terminal bookkeeping shared by ``_run_one_brief`` (clean finish) and ``resume_delegation``.

    A child that SUBMITTED an async background run and then stopped is NOT finished — its real answer
    arrives only when that job completes. Detect the in-flight run left under the child's session and,
    if present, PARK the child (:func:`_stamp_child_pending`, non-terminal, no ``ended_at``) so the
    gateway reawakens it when the job finishes; otherwise stamp its durable terminal outcome
    (:func:`_stamp_child_outcome`, h7/SOFT-1514 — CHILDREN ONLY, the host session is never reached).
    Either way, retain the child in the gateway LRU (SOFT-2464 Option B) so a later background wake
    serves THIS same warm object — load-bearing for the finished child (warm replay) and, more so, for
    the PENDING child, which MUST survive to be reawakened.

    Both stamp and retain are best-effort: neither observability nor cache retention may break a
    delegation, and off a gateway (unit tests) there is nothing to retain.

    Parameters
    ----------
    child : Any
        The just-stopped child ``ScigentAgent`` (retained by ``session_id``).
    result :
        The child's ``run_conversation`` result; reads ``session_id``, ``exit_reason`` and
        ``iterations_used``.
    gateway : Any
        The owning gateway context, or ``None`` (unit-test paths) — retention is skipped when absent.

    Returns
    -------
    bool
        ``True`` iff the child left an in-flight background run and was PARKED (pending) rather than
        stamped terminal — the caller uses this to build its status-only vs. full result envelope.
    """
    left_inflight_job = _child_left_inflight_background_run(result.session_id)
    if left_inflight_job:
        _stamp_child_pending(result.session_id)
    elif not defer_terminal_outcome:
        from scigent.delegation.query import terminal_status

        _stamp_child_outcome(
            result.session_id,
            status=terminal_status(result.exit_reason),
            exit_reason=result.exit_reason,
            iterations_used=result.iterations_used,
        )

    _retain_child_after_run(child, gateway)

    return left_inflight_job


# L2 (SOFT-2139): the NON-terminal status a delegate carries after its run raised mid-flight (a
# transient model fault that survived the L1 router retries, or any other escape from the child
# kernel loop). Deliberately non-terminal (like ``_PENDING_STATUS``, no ``ended_at``) so the child
# stays resumable — ``resume_delegation`` (L3) re-enters it by session_id and continues from its
# rehydrated transcript. Kept out of ``terminal_status``'s vocabulary on purpose.
_INTERRUPTED_STATUS = "interrupted"


def _stamp_child_interrupted(session_id: str | None) -> None:
    """L2 (SOFT-2139): mark a child ``interrupted`` (non-terminal, no ended_at) after its run raised,
    so its partial work is readable (``get_delegation_result``) and it stays resumable
    (``resume_delegation``). Never raises — best-effort, mirrors ``_stamp_child_pending``."""
    if not session_id or _child_parked_status(session_id) is not None:
        return  # a parked child keeps its park: it is already resumable
    try:
        from scigent.state.db import get_state_db

        get_state_db().set_session_status(session_id, _INTERRUPTED_STATUS)
    except Exception:  # noqa: BLE001 — best-effort
        pass


def _handle_interrupted_child(child: Any, exc: BaseException, *, persona: str, gateway: Any = None) -> dict[str, Any]:
    """L2 (SOFT-2139): turn a mid-run child crash into a structured, resumable failure result.

    Stamps the child ``interrupted`` (non-terminal → resumable), retains it in the gateway LRU so a
    later :func:`resume_delegation` serves the same warm object, reads whatever it produced before
    dying, and returns an ``ok=False`` envelope carrying that partial text + a resume hint. Never
    raises — every step is best-effort; the worst case is the pre-L2 behaviour (a bare failure dict).
    """
    session_id = getattr(child, "session_id", None)
    err = f"{type(exc).__name__}: {exc}"
    logger.warning("delegation: child %s interrupted mid-run (%s)", session_id, err, exc_info=True)
    _stamp_child_interrupted(session_id)
    if session_id:
        # SOFT-2826 §B.1: whatever the child had open when it crashed is dead — a resume re-enters and
        # opens fresh calls of its own, so the leaked entry must not linger to haunt the HOST's
        # transcript as a permanent spinner. Interrupted is non-terminal (never reaches
        # ``_stamp_child_outcome``'s discard), so this path needs its own reap.
        _release_child_runtime(session_id)
    # Retain warm so resume_delegation (L3) serves THIS object (its rehydrated transcript + ephemeral
    # runtime state), not a cold rebuild. Mirrors the clean-finish retain below; best-effort.
    if gateway is not None:
        try:
            gateway.retain_completed_delegate(child)
        except Exception:  # noqa: BLE001 — best-effort; cache retention must never mask the failure
            pass
    partial = ""
    if session_id:
        try:
            from scigent.state.db import get_state_db

            partial = _final_assistant_text(get_state_db().load_transcript(session_id))
        except Exception:  # noqa: BLE001 — a read failure just means no partial text to hand back
            partial = ""
    if not _collapsed(partial):
        # SOFT-3118 delivery residual: the durable transcript is EMPTY exactly when this path matters
        # most. `ScigentAgent._persist` runs after `_kernel` returns and is not in a `finally`, so a turn
        # killed mid-stream by `abort_inflight` flushes nothing at all — a first-turn child hands back
        # "" while the text it had already generated sits on the exception nobody read. The provider
        # populates `StreamAborted.partial_text` for precisely this consumer. Durable text still wins
        # when there is any: it covers every turn the child completed, not one aborted read.
        #
        # Gated on the COLLAPSED value (see `_collapsed`): a transcript tail of "  \n\t " is raw-truthy
        # and content-empty, and taking it would shadow the real text sitting on the exception.
        from scigent.model.inflight import StreamAborted

        partial = str(getattr(exc, "partial_text", "") or "") if isinstance(exc, StreamAborted) else ""
    if not _collapsed(partial):
        # Normalised, so every downstream "is there content?" question gets the same answer this one
        # did — the producer and `runner._prepend_background_block` must not disagree about whitespace.
        partial = ""
    envelope = {
        "ok": False,
        "error": err,
        "persona": persona,
        "child_session_id": session_id,
        "status": _INTERRUPTED_STATUS,
        "resumable": True,
        "partial_text": partial,
        "hint": (
            "The delegated worker was interrupted mid-run; its partial work is preserved. "
            "Call resume_delegation(child_session_id) to continue from where it stopped, or read "
            "the partial output above."
        ),
    }
    if _stop_requested_on_record(session_id):
        # SOFT-3118 delivery residual: a stop is not a failure. `_background_summary` keys the
        # distinction off `exit_reason` alone, so without this an interruption the USER asked for was
        # narrated "background task FAILED — StreamAborted: …" — an error report for a deliberate act.
        # Keyed on the stop BOOKKEEPING, never on `isinstance(exc, StreamAborted)`: a stream aborts
        # for reasons nobody asked for (a dropped socket, a provider hangup), and those must keep
        # their failure semantics.
        envelope["exit_reason"] = _STOP_EXIT_REASON
    return envelope


def _deadline_outcome(
    envelope: dict[str, Any], exc: BaseException, watchdog: _DeadlineWatchdog | None = None
) -> dict[str, Any]:
    """DL-2: a turn the deadline watchdog aborted ended on its DEADLINE, not on a crash or a stop.

    ``_handle_interrupted_child`` stamped it ``interrupted`` (resumable); the cooperative loop-head
    check would have exited it ``wall_clock_timeout`` / ``tree_timeout``, which is terminal. Stamp and
    report that same outcome, so a deadline means the same thing whichever check caught it. A stop
    the user asked for (``exit_reason`` already set by the stop bookkeeping) keeps its stop shape.

    The envelope is REBUILT, not patched: the interrupted envelope's ``error`` (``StreamAborted: …``)
    and its "call resume_delegation" hint are both false for a terminal timeout (resume refuses a
    ``timeout`` row), and ``ok`` follows ``classify_exit`` exactly as the loop-head timeout's does.
    ``watchdog`` defaults to the session's live one (a re-drive's re-arm replaces the original).
    """
    from scigent.model.inflight import StreamAborted

    session_id = envelope.get("child_session_id")
    if watchdog is None and session_id:
        with _DEADLINE_WATCHDOGS_LOCK:
            watchdog = _DEADLINE_WATCHDOGS.get(str(session_id))
    reason = watchdog.fired if watchdog is not None else None
    if reason is None or not isinstance(exc, StreamAborted) or envelope.get("exit_reason"):
        return envelope
    from scigent.delegation.query import classify_exit, terminal_status

    status = terminal_status(reason)
    _stamp_child_outcome(session_id, status=status, exit_reason=reason)
    partial = str(envelope.get("partial_text") or "")
    return {
        "ok": classify_exit(reason).delivered_ok,
        "persona": envelope.get("persona"),
        "child_session_id": session_id,
        "status": status,
        "exit_reason": reason,
        "resumable": False,
        "text": partial,
        "partial_text": partial,
        "tool_calls": [],
    }


def _stop_requested_on_record(session_id: str | None) -> bool:
    """Whether a stop was ASKED FOR on this child, by either bookkeeping leg (SOFT-3118 residual).

    Both legs are needed and neither subsumes the other. ``stop_registry`` is RAM and single-process
    but survives the child's deregistration, so it answers for a child stopped in this process even
    after its run returned; ``sessions.stop_requested_at`` is the durable marker
    ``stop_child_execution`` writes, and is the ONLY record of a stop delivered before a gateway
    restart, or through a door (a parked child, the UI's Stop) that never reached the RAM index.
    Never raises: an unreadable row means "no stop on record", which degrades to today's behaviour.
    """
    if not session_id:
        return False
    if stop_registry.stop_requested(session_id):
        return True
    try:
        from scigent.state.db import get_state_db

        row = get_state_db().get_session(session_id)
    except Exception:  # noqa: BLE001 — a read fault must not invent a stop, nor break the interrupt path
        logger.debug("delegation: durable stop marker unreadable for %s", session_id, exc_info=True)
        return False
    return bool(row and row.get("stop_requested_at"))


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
    """SOFT-2378 + SOFT-2464 (durable): persist the child's spawn-time runtime state to its session
    row so a COLD rehydrate can restore it (see StateDB.set_delegate_runtime + gateway._make_agent).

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

    Shared by ``_run_one_brief`` (foreground / fan-out / background-thread) and ``delegate_task``'s background
    PRE-CHECK, so a malformed delegation (unknown / non-specialist persona, empty scope, bad allowlist)
    returns the SAME structured error dict synchronously on EVERY path — including the async-default path,
    where it must error BEFORE the background thread is ever spawned (immediate feedback, not a deferred
    ``ChildFinishedEvent`` failure). Returns ``{"error": {...}}`` or a resolved child payload that
    also carries deterministic ``unavailable_tools`` and ``child_advisory`` availability state.

    The ``"specialist"`` gate MUST stay BEFORE ``resolve_persona_tools`` (a non-specialist is refused without
    resolving anything — pinned by ``test_non_specialist_gate_fires_before_tool_resolution``).
    """
    # Persona (registry) takes precedence over allowlist (parent). A persona-scoped child is seeded from the
    # FULL registry by its DECLARED tool_scope (so a host-spawned specialist can reach tools the now-narrow
    # parent never advertised) and adopts the persona's identity. The empty-persona path is the legacy ad-hoc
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
    #   3b. SOFT-2400 (Task 7) — drop the six builtin names (``Read``/``Glob``/``Grep``/``Write``/
    #      ``Edit``/``Bash``). The kernel no longer builds file builtins (X1; code-dev Q3), so a parent
    #      should never publish ToolSpecs under those names; stripping them keeps any such spec (a
    #      closure over the PARENT's dir/cwd) from reaching the child, for the same reason as #3.
    #   4. the caller's allowlist.
    from scigent.agents.capability_policy import ALL_BUILTINS, profile_builtins
    from scigent.kernel.agent import META_TOOL_NAMES
    from scigent.profile.role import resolve_access_context
    from scigent.skills.exposure import visible_tool_specs

    visible_parent = visible_tool_specs(list(parent_tools), ctx=resolve_access_context(config))
    allow = {n.strip() for n in tool_allowlist.split(",") if n.strip()}
    child_tools = [
        t
        # SOFT-2570: both floors applied via the shared helper, so neither can be forgotten on one of
        # the two paths that build child_tools. Applied BEFORE the allowlist clause below, and so
        # unconditionally — the clause is `(not allow or t.name in allow)`, which RETAINS a tool an
        # explicit allowlist names, so a containment check placed after it would leak.
        for t in _strip_non_advertisable(visible_parent, parent_declared_tool_scope=parent_declared_tool_scope)
        if t.name not in META_TOOL_NAMES and t.name not in ALL_BUILTINS and (not allow or t.name in allow)
    ]
    if not child_tools and allow:
        # SOFT-2400 (Task 7): stripping ALL_BUILTINS above means an allowlist SATISFIED ENTIRELY BY
        # kernel file builtins (e.g. tool_allowlist="Read") now legitimately empties `child_tools`
        # here too — the child's own `__init__` installs a FRESH Read/Glob/... bound to ITS OWN
        # session artifact dir once its capability profile grants it, so that is not the "nothing
        # matched" failure this guard exists to catch. Recompute which of the allowlist's names are
        # builtins the child's ACTUAL profile grants (or, when the allowlist is empty, everything that
        # profile grants — the empty-allowlist case `test_adhoc_child_gets_analyst_builtins` pins): if
        # that set is non-empty, at least one allowlist entry will be satisfied by the child's OWN
        # forthcoming builtin, so `child_tools` being empty here is expected, not an error. An
        # allowlist backed by NEITHER a builtin the profile grants NOR anything inherited above (e.g.
        # "no_such_tool") still has an empty `requested_builtins` and correctly falls through to the
        # error.
        #
        # Resolved from `_ADHOC_CHILD_PROFILE` (not the flat `ALL_BUILTINS` constant used for the
        # strip above) so this stays an ENFORCED invariant rather than a coincidence: if the ad-hoc
        # path's profile is ever repointed at something narrower than `analyst`, `profile_builtins`
        # reflects that automatically here too — the same constant `_adhoc_child_manifest` stamps onto
        # the child's manifest, so the two can never silently drift apart.
        granted_builtins = profile_builtins(_ADHOC_CHILD_PROFILE)
        requested_builtins = (allow & granted_builtins) if allow else granted_builtins
        if not requested_builtins:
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

    ``model=""`` is load-bearing, not a placeholder. ``AgentManifest.model`` defaults to
    ``"claude-opus-5"`` (``registry.py``), and ``_run_one_brief`` sets ``child._worker_model_override``
    for any manifest with a truthy ``model``. A default-valued synthetic manifest would therefore PIN
    every ad-hoc child to that hardcoded id, discarding both the ``[1m]`` suffix and any configured
    ``config.worker_model`` — an override smuggled in by a security fix. (It is no longer a *tier*
    promotion: ``config.worker_model`` defaults to the same ``claude-opus-5``.) The empty string is falsy, so the existing guard routes to the same fallback the
    ``None``-manifest path used, and ``test_legacy_allowlist_child_has_no_model_override`` stays green.

    ``skill_scope=[]`` bounds the child's L6 skill index to nothing — a deliberate tightening from
    the ``None``-manifest passthrough this path used to inherit. The equivalent bound is still
    missing on the OTHER synthetic manifest this module's sibling builds for a rehydrated resume
    (``_bounded_delegate_manifest`` in ``scigent/gateway/runner.py``); that gap is filed separately as
    SOFT-2404, not fixed here.

    This exact grant is SPAWN-TIME only — nothing persists it, so a resumed child cannot get its real
    tool set back. What a resume DOES get is bounded rather than host: SOFT-2364 made the gateway refuse
    to source authority from ``scigent_host`` or ``delegated_worker`` on a ``spawn_kind='delegate'`` row, so
    a rehydrated ad-hoc child restores with an EMPTY grant (``_bounded_delegate_manifest`` in
    ``scigent/gateway/runner.py``) instead of the host's ``tool_reachable=["*"]``. Empty ⊆ this grant, so
    "reachable ⊆ advertised" survives the round trip; restoring the grant ITSELF needs a persisted
    column and is SOFT-2378.

    ``capability_profile=_ADHOC_CHILD_PROFILE`` (``"analyst"``, SOFT-2400): per the ratified
    capability matrix, an ad-hoc delegated child gets the ``analyst`` kernel-capability posture —
    the same file-builtin/meta grant as the analysis specialists. ``capability_policy.resolve_capability`` reads this straight
    off the manifest. Sourced from the module constant (Task 7) rather than a second ``"analyst"``
    literal, so it and ``_resolve_child_scope``'s emptiness-check guard — which needs to know
    exactly which builtins THIS profile grants — can never silently drift apart.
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


_CompletionReviewStatus = Literal[
    "skipped",
    "accepted",
    "unreviewed",
    "pending",
    "no_progress",
    "budget_exhausted",
    "round_cap",
]


@dataclass(frozen=True, slots=True)
class _CompletionReviewOutcome:
    """Host-owned completion-review disposition carried to the delivery boundary."""

    status: _CompletionReviewStatus
    concerns: tuple[str, ...]
    review_rounds: int
    rejection_count: int
    budget_interventions: int

    def to_dict(self) -> dict[str, Any]:
        """Return the additive JSON-safe envelope representation."""
        return {
            "status": self.status,
            "concerns": list(self.concerns),
            "review_rounds": self.review_rounds,
            "rejection_count": self.rejection_count,
            "budget_interventions": self.budget_interventions,
        }


def _completion_review_text(text: str, outcome: _CompletionReviewOutcome) -> str:
    """Prepend material completion-review state to parent-visible result text."""
    if outcome.status == "accepted" and outcome.budget_interventions:
        return f"completion_review accepted after budget:intervention={outcome.budget_interventions}.\n\n{text}"
    if outcome.status not in {"no_progress", "budget_exhausted", "round_cap"}:
        return text
    terminal = {
        "no_progress": "completion review stopped because repeated rejections made no material progress",
        "budget_exhausted": "completion review stopped because the host-owned revision budget was exhausted",
        "round_cap": "completion review stopped at the host-owned hard round cap",
    }[outcome.status]
    concern_block = "\n".join(f"  - {concern}" for concern in outcome.concerns)
    notice = (
        f"{outcome.status}: {terminal} after {outcome.rejection_count} rejection(s); "
        f"budget:intervention={outcome.budget_interventions}."
    )
    if concern_block:
        notice = f"{notice}\nUnresolved concerns:\n{concern_block}"
    return f"{notice}\n\n{text}"


def _fold_unresolved_into_text(text: str, unresolved: list[str]) -> str:
    """Compatibility wrapper for the former generic revisions-exhausted formatter."""
    if not unresolved:
        return text
    outcome = _CompletionReviewOutcome(
        status="budget_exhausted",
        concerns=tuple(unresolved),
        review_rounds=0,
        rejection_count=0,
        budget_interventions=0,
    )
    return _completion_review_text(text, outcome)


def _normalize_completion_review_outcome(value: Any) -> _CompletionReviewOutcome:
    """Adapt legacy list-shaped test doubles at the outer envelope seam only."""
    if isinstance(value, _CompletionReviewOutcome):
        return value
    concerns = tuple(str(concern) for concern in value) if isinstance(value, list) else ()
    return _CompletionReviewOutcome(
        status="budget_exhausted" if concerns else "accepted",
        concerns=concerns,
        review_rounds=0,
        rejection_count=0,
        budget_interventions=0,
    )


def _completion_review_metadata(outcome: _CompletionReviewOutcome) -> dict[str, Any]:
    """Build additive envelope metadata, retaining the legacy adverse-concern field."""
    metadata: dict[str, Any] = {"completion_review": outcome.to_dict()}
    if outcome.status in {"no_progress", "budget_exhausted", "round_cap"} and outcome.concerns:
        metadata["review_unresolved"] = list(outcome.concerns)
    return metadata


# SOFT-2707 (WU-MED): a hard ceiling on the reviewer⇄persona revise loop. Belt-and-suspenders over
# the rabbit-hole budget: a flaky budget READ fail-opens to "proceed" (a review must never break a
# delegation), so without this cap a persistently-degraded budget could re-drive unboundedly. The
# budget's own N-tiers normally stop the loop well before this.
_MAX_COMPLETION_ROUNDS = 6

# SOFT-2707 no-progress guard: stop the revise cycle early when the SAME reviewer concern persists
# across this many CONSECUTIVE re-driven rounds — a signal the defect is not fixable by re-running
# (re-driving is just re-sampling it) rather than spending the whole budget. Deliberately LENIENT: a
# fix that lands on the 2nd attempt must be allowed, so the guard needs 2 consecutive UNCHANGED rounds
# (i.e. the persona got ~2 real revision attempts) before it fires — never on the first repeat.
_NO_PROGRESS_STREAK_LIMIT = 2

# Broad same-substance rejections include the first rejection in their streak. The reviewer emits
# only text; this host-owned ceiling cannot be raised by model output.
_NO_PROGRESS_REJECTION_LIMIT = 4


class _CompletionRedriveInterrupted(Exception):
    """A persona revision raised; keep it distinct from reviewer-infrastructure failure."""

    def __init__(self, original: BaseException) -> None:
        super().__init__(str(original))
        self.original = original


def _completion_review_concerns(verdict: Any) -> tuple[str, ...]:
    """Return itemized concerns, falling back to rationale for a bare red verdict."""
    itemized = tuple(
        str(issue.text)
        for issue in (getattr(verdict, "issues", None) or [])
        if str(getattr(issue, "text", "") or "").strip()
    )
    if itemized:
        return itemized
    rationale = str(getattr(verdict, "rationale", "") or getattr(verdict, "suggested_revisions", "") or "").strip()
    return (rationale,) if rationale else ()


def _run_completion_review(
    *,
    reviewer_enabled: bool,
    child: Any,
    child_agent_id: str,
    result: Any,
    task_brief: str,
    parent_session_id: str,
    gateway: Any,
    parent_unattended: bool = False,
) -> tuple[Any, _CompletionReviewOutcome]:
    """SOFT-2707 (WU-B+D+F): the post-completion reviewer⇄persona revise cycle.

    Fires ONLY for a persona whose ``review_gates`` include ``post_exec`` on a WARM/live child — the
    in-thread retained object we still hold here. Cold (LRU-evicted) children are deferred to a later
    version; here the child is always warm (we own the object across the run in ``_run_one_brief``).

    Returns a possibly re-driven result plus a typed review disposition. Adverse terminals preserve
    the last specialist result and unresolved concerns; reviewer infrastructure faults remain
    fail-open and return ``unreviewed``.

    FAIL-OPEN: any reviewer-infra error (transport / DB / parse) is caught, logged, counted, and the
    current result is returned untouched — a review must never break a delegation. The manifest
    lookup + cycle construction sit INSIDE the fail-open try (WU-MED) so a fault there fails open too."""
    if not reviewer_enabled:
        return result, _CompletionReviewOutcome(
            status="skipped",
            concerns=(),
            review_rounds=0,
            rejection_count=0,
            budget_interventions=0,
        )

    from scigent.kernel.activity import NOOP_EMITTER
    from scigent.kernel.agent import safe_evaluate_rabbit_hole_budget

    global _completion_review_degrade_count

    child_sid = result.session_id
    outcome = _CompletionReviewOutcome(
        status="skipped",
        concerns=(),
        review_rounds=0,
        rejection_count=0,
        budget_interventions=0,
    )
    review_rounds = 0
    rejection_count = 0
    budget_interventions = 0
    partial = partial_result_descriptor(getattr(result, "exit_reason", None), child_sid)
    if partial is not None and partial.get("retrievable"):
        return result, outcome
    if _child_parked_status(child_sid) is not None:
        # DECISIONS 2026-12-24 "No wrap-up": a child paused at its iteration budget (or parked) is not
        # finished, and a revision turn would re-drive it — an automatic resume. Its parent resumes it.
        return result, outcome
    # WU-H4a: the child's iterations are per-run, so a re-drive REPLACES ``result`` and its
    # ``iterations_used`` reports only that LAST round. Accumulate across every round so the
    # envelope reflects the whole reviewer⇄persona cycle. Seed with the first run's count.
    total_iterations = int(getattr(result, "iterations_used", 0) or 0)
    cycle = None
    try:
        from scigent.agents.registry import get_agents_registry
        from scigent.review.completion_cycle import (
            CompletionReviewCycle,
            advance_concern_streaks,
            advance_rejection_streak,
            concern_signatures,
            rejection_signature,
        )

        manifest = get_agents_registry().get(child_agent_id)
        if manifest is None or "post_exec" not in getattr(manifest, "review_gates", ()):
            return result, outcome  # librarian & unknown agents → no completion review

        # state_db: the SAME durable store the reviewer writes its denial audit rows into, so WU-E's
        # count_reviewer_denials reads the very rows this cycle records.
        state_db = child.state_db
        cycle = CompletionReviewCycle(
            router=child.router,
            state_db=state_db,
            parent_session_id=parent_session_id,
            child_session_id=child_sid,
            activity_emitter=getattr(child, "_activity_emitter", None) or NOOP_EMITTER,
            trace_id=getattr(child, "_trace_id", ""),
        )
        redrives = 0
        concern_streaks: list = []  # [(signature, streak)] carried round-to-round, PER concern
        previous_rejection_signature: frozenset[str] = frozenset()
        rejection_streak = 0
        while True:
            review_rounds += 1
            verdict = cycle.review(result.text, user_request=task_brief)
            if not cycle.blocks(verdict):
                outcome = _CompletionReviewOutcome(
                    status="accepted",
                    concerns=(),
                    review_rounds=review_rounds,
                    rejection_count=rejection_count,
                    budget_interventions=budget_interventions,
                )
                break  # green (or advisory-only) → deliverable stands
            rejection_count += 1
            concerns = _completion_review_concerns(verdict)
            # SOFT-2707 no-progress guard: if ANY single concern keeps resurfacing UNCHANGED across
            # consecutive re-drives, that specific defect is not fixable by re-running (re-driving just
            # re-samples it) and will always block the deliverable — stop rather than burn the whole
            # budget. Tracked PER concern (not whole-set) so a stagnant blocker is caught even while the
            # persona resolves OTHER concerns or new ones appear. LENIENT: fires only after a concern is
            # unchanged for _NO_PROGRESS_STREAK_LIMIT consecutive rounds, so the persona gets ~2 real
            # revision attempts at it (a fix that lands on attempt 2 is allowed; a concern that is
            # resolved drops out and its streak is forgotten).
            concern_streaks, max_streak = advance_concern_streaks(concern_streaks, concern_signatures(verdict))
            previous_rejection_signature, rejection_streak = advance_rejection_streak(
                previous_rejection_signature,
                rejection_streak,
                rejection_signature(verdict),
            )
            if max_streak >= _NO_PROGRESS_STREAK_LIMIT:
                outcome = _CompletionReviewOutcome(
                    status="no_progress",
                    concerns=concerns,
                    review_rounds=review_rounds,
                    rejection_count=rejection_count,
                    budget_interventions=budget_interventions,
                )
                logger.info(
                    "completion review: a concern persisted %d consecutive rounds for %s (child=%s); "
                    "stopping early (no-progress guard) instead of exhausting the budget — re-driving is "
                    "not resolving it, and it will keep blocking the deliverable",
                    max_streak + 1,
                    child_agent_id,
                    child_sid,
                )
                break
            if rejection_streak >= _NO_PROGRESS_REJECTION_LIMIT:
                outcome = _CompletionReviewOutcome(
                    status="no_progress",
                    concerns=concerns,
                    review_rounds=review_rounds,
                    rejection_count=rejection_count,
                    budget_interventions=budget_interventions,
                )
                logger.info(
                    "completion review: %d same-substance rejections for %s (child=%s); "
                    "stopping on no progress before another budget decision",
                    rejection_streak,
                    child_agent_id,
                    child_sid,
                )
                break
            # WU-MED: hard round cap — a flaky budget READ fail-opens to "proceed", so cap the
            # re-drives regardless. Carry the current concerns forward when the cap is hit.
            if redrives >= _MAX_COMPLETION_ROUNDS:
                outcome = _CompletionReviewOutcome(
                    status="round_cap",
                    concerns=concerns,
                    review_rounds=review_rounds,
                    rejection_count=rejection_count,
                    budget_interventions=budget_interventions,
                )
                logger.warning(
                    "completion review hit the hard round cap (%d) for %s (child=%s); "
                    "carrying unresolved concerns forward",
                    _MAX_COMPLETION_ROUNDS,
                    child_agent_id,
                    child_sid,
                )
                break
            # WU-H1: pass turn_id=None (WU-E made it optional). The denials are audited with the
            # reviewer's own turn namespace, NOT child._turn_id — threading the child's turn_id here
            # would intermittently EXCLUDE a real denial and under-count the N-tier. The current
            # round's denial is written before this read and SHOULD count.
            budget, _msg = safe_evaluate_rabbit_hole_budget(
                state_db,
                session_id=parent_session_id,
                turn_id=None,
                tool_name="persona_completion",
                args={"child_session_id": child_sid},
            )
            if budget == "block":
                # Revisions exhausted → stop and carry the unresolved concerns forward (WU-F).
                outcome = _CompletionReviewOutcome(
                    status="budget_exhausted",
                    concerns=concerns,
                    review_rounds=review_rounds,
                    rejection_count=rejection_count,
                    budget_interventions=budget_interventions,
                )
                break
            if budget == "intervene":
                budget_interventions += 1
            framing = "step_back" if budget == "intervene" else "revise"
            with claim_session_run(child_sid):
                # WU-H4b: re-arm only the per-CHILD deadline; PRESERVE the tree deadline. Re-granting
                # the tree budget every round would uncap the whole subtree's wall-clock ceiling.
                rearm_delegation_seatbelts(child, reset_tree=False)
                # A revision is still a delegated-child turn. Restore the delegation-depth ContextVar
                # around it exactly as the initial run does; otherwise a revised child is one level
                # shallower and can exceed the configured recursion ceiling through a nested delegate.
                _enter()
                try:
                    result = child.run_conversation(
                        cycle.feedback(framing),
                        origin="composed",
                        human_present_to_answer=True,
                        user_message_authorized=False,
                    )
                except SessionRunBusyError:
                    raise
                except Exception as exc:  # preserve the child's resumable interrupted lifecycle
                    raise _CompletionRedriveInterrupted(exc) from exc
                finally:
                    # SOFT-3116: end this revision-round's response group on the child's SSE
                    # stream so its per-turn replay buffer (if any) clears now, symmetric with the initial
                    # run's finally. Every completion-review revision is its OWN round, so each needs its
                    # own close — else round 2+ streams under round 1's group and duplicates on refresh.
                    child_sid = getattr(child, "session_id", None)
                    if child_sid is not None:
                        from scigent.delegation.child_streams import close_child_stream_round

                        close_child_stream_round(
                            child_sid,
                            through_turn_id=getattr(child, "_turn_id", None),
                        )
                    _exit()
            total_iterations += int(getattr(result, "iterations_used", 0) or 0)
            redrives += 1
            # A revision may legitimately submit an async background run. That output is not a final
            # deliverable: stop reviewing now so the caller can park/retain the child and let the wake
            # path deliver the real result. Continuing would review the pending stub and could re-drive
            # the same child into a duplicate submission.
            if _child_left_inflight_background_run(result.session_id):
                outcome = _CompletionReviewOutcome(
                    status="pending",
                    concerns=(),
                    review_rounds=review_rounds,
                    rejection_count=rejection_count,
                    budget_interventions=budget_interventions,
                )
                break
    except SessionRunBusyError:
        raise
    except _CompletionRedriveInterrupted:
        raise
    except Exception:  # noqa: BLE001 — fail-open: a reviewer infra fault must not break delegation
        _completion_review_degrade_count += 1
        logger.warning(
            "completion review failed for %s (child=%s); returning current result un-reviewed",
            child_agent_id,
            child_sid,
            exc_info=True,
        )
        outcome = _CompletionReviewOutcome(
            status="unreviewed",
            concerns=(),
            review_rounds=review_rounds,
            rejection_count=rejection_count,
            budget_interventions=budget_interventions,
        )
        return result, outcome  # ``finally`` below stamps the wave with this fail-open disposition
    finally:
        if cycle is not None:  # guarded: construction may have raised before ``cycle`` was bound
            cycle.resolve(outcome.status)

    # WU-H4a: stamp the accumulated iteration total onto the final result so the envelope (built from
    # ``result.iterations_used``) reports the whole cycle, not just the last re-drive. Best-effort —
    # a frozen/odd result object simply keeps its own count. (cost_usd is session-CUMULATIVE, so the
    # last result already carries the full spend — no accumulation needed there.)
    try:
        result.iterations_used = total_iterations
    except Exception:  # noqa: BLE001 — never let a bookkeeping stamp break a delegation
        pass

    # WU-F: on exhaustion, escalate through SOFT-2518's existing seam WHEN the turn is unattended.
    # The kernel's own escalation path (ResultDict.review_escalations → runner._maybe_escalate_review)
    # never fires here (this is a post-run hook outside run_turn), so publish the same event directly.
    # Gate on the PARENT turn's attendedness (parent_unattended, threaded via parent_ctx): a delegate
    # child's OWN _turn_unattended is always False (its composed run folds busy messages, and
    # attendedness is per-agent, never inherited) — so it can never tell whether a human saw the run.
    if outcome.status in {"no_progress", "budget_exhausted", "round_cap"} and gateway is not None and parent_unattended:
        try:
            from scigent.gateway.events import REVIEW_ESCALATED, ReviewEscalatedEvent

            event_outcome = "no-progress" if outcome.status == "no_progress" else "revisions-exhausted"

            REVIEW_ESCALATED.publish(
                ReviewEscalatedEvent(
                    session_id=parent_session_id,
                    severity="blocking",
                    summary=f"⚠️ Blocked on an unattended run — persona_completion: {event_outcome} ({child_agent_id})",
                    outcomes=(event_outcome,),
                    # session_id is the PARENT's but turn_id is the CHILD's — a namespace mismatch. It is
                    # harmless today because turn_id is only an event annotation here (NOT a dedup/budget
                    # key), so no cross-namespace lookup is ever keyed on (parent_session_id, child_turn_id).
                    turn_id=getattr(child, "_turn_id", None),  # event annotation only (NOT a dedup/budget key)
                )
            )
        except Exception:  # noqa: BLE001 — escalation is best-effort; never perturb the delegation
            logger.warning("completion-review escalation publish failed (child=%s)", child_sid, exc_info=True)

    return result, outcome


def _child_brief_prefix(parent_session_id: str, child_advisory: str | None) -> str:
    """The child brief prefix (L8 ``system_prompt_extras``) for the legacy rail and the fan-out mint
    path alike. Its ONE authored home is ``delegation/prompts/child_brief_prefix.md``, composed by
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


def _construct_child_agent(
    *,
    config: Any,
    parent_session_id: str,
    child_agent_id: str,
    child_manifest: Any,
    child_tools: list[ToolSpec],
    child_brief: str,
    runtime_db: Any,
) -> Any:
    """Build ONE delegated child ``ScigentAgent`` (its ``sessions`` row is INSERTed by the constructor).

    Extracted from ``_run_one_brief`` (wave 2, workstream D) unchanged: this stays delegation's SOLE
    ``ScigentAgent`` construction site, shared by the legacy rail and the fan-out mint path
    (``_mint_fanout_child``), so a fan-out child row is byte-for-byte the row a legacy child gets.
    """
    from scigent.kernel.agent import ScigentAgent
    from scigent.kernel.callbacks import Callbacks

    # Build the child agent. Note: bg_review is disabled on children — only the
    # parent's bg_review writes findings, to keep the lineage clean.
    child_callbacks = Callbacks.noop()  # children don't stream to the user
    specialist_runtime = _specialist_runtime_snapshot(
        config=config,
        parent_session_id=parent_session_id,
        child_manifest=child_manifest,
        runtime_db=runtime_db,
    )
    child = ScigentAgent(
        config=config,
        state_db=runtime_db,
        active_agent_id=child_agent_id,
        agent_manifest=child_manifest,
        tools=child_tools,
        system_prompt_extras=child_brief,
        callbacks=child_callbacks,
        parent_session_id=parent_session_id,
        # SOFT-2818: a delegated child belongs to whoever owns its PARENT. Without this the
        # constructor falls back to the process-global ``get_profile()`` — always the bare
        # ``LocalProfile()`` default — so the child row was owned by ``local`` while its parent
        # belonged to the real caller, and every session-scoped web route (all gated on
        # ``_assert_owned``) 403'd the very user who started the delegation. The profile also
        # scopes the child's memory snapshot, library paths and artifact dir, so a ``local``
        # fallback mis-tenants the whole run, not just the row.
        #
        # Derived from the durable parent ROW rather than threaded through ``set_parent_context``:
        # the row is authoritative, ``parent_session_id`` is always in hand, and it is the pattern
        # the reviewer spawn already uses (``review/completion_cycle.py``). A FRESH LocalProfile
        # per child is required, never the parent's object by reference —
        # ``ScigentAgent.__init__`` writes ``profile.user_id_int``/``project_id_int`` in place, and a
        # shared object would let a child mutate its parent's profile across the thread hop.
        profile=_child_profile(parent_session_id),
        spawn_kind="delegate",  # host-spawned worker — lineage edge is a delegation (not fork/detach)
        worker_runtime=specialist_runtime,
    )
    child.bg_review_enabled = False
    # PR-3: a delegated PERSONA child runs on its declared manifest.model (e.g. Sonnet for
    # librarian) rather than the default worker tier. Guarded on child_manifest —
    # the legacy allowlist path (child_manifest is None) leaves the override None, so it (and
    # the host) keep config.worker_model (+[1m]). Threaded into _call_llm → router.send.
    if child_manifest is not None and getattr(child_manifest, "model", None):
        child._worker_model_override = child_manifest.model  # type: ignore[attr-defined]
    return child


def _scoped_legacy_child(func: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Wave 2 (workstream D): run ``_run_one_brief`` in the legacy child's runtime envelope.

    Inert (a straight call) unless ``SCIGENT_PERSISTENT_SESSIONS`` or ``SCIGENT_CAPACITY_MANAGER``:

    * persistent sessions: ``worker_process.LIVE_SESSION_ELIGIBLE`` is False for the child's whole run
      (initial turn AND completion-review re-drives), so the router never gives a legacy child a
      persistent ``session_key`` (WAVE2_INTERFACES.md §5.A/§5.D). Token-reset, so a direct call on a
      host thread cannot leak the flag into the host.
    * capacity manager: one ``ephemeral_weight_mb`` permit (``kind="legacy_child"``) is held for the
      run; a red-pressure wait queues and never reroutes (plan §4.4). Only a wait for THIS permit past
      ``capacity_admission_wait_s`` becomes the ``capacity_busy`` refusal (nothing was started).
    """

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        config = kwargs.get("config")
        persistent = bool(getattr(config, "persistent_sessions", False))
        capacity = bool(getattr(config, "capacity_manager", False))
        if not (persistent or capacity):
            return func(*args, **kwargs)
        permit = None
        if capacity:
            from scigent.runtime.capacity import CapacityTimeout, get_capacity_manager

            cap = get_capacity_manager(config)
            try:
                permit = cap.semaphore.acquire(cap.ephemeral_weight_mb(), kind="legacy_child")
            except CapacityTimeout as exc:
                return {
                    "ok": False,
                    "error": exc.code,
                    "waited_s": round(exc.waited_s, 3),
                    "hint": "No memory headroom for another delegated child right now; retry later.",
                }
        from scigent.model.providers import worker_process

        var = token = permit_token = None
        try:
            if persistent:
                var = getattr(worker_process, "LIVE_SESSION_ELIGIBLE", None)
                if var is not None:
                    token = var.set(False)
            if permit is not None:
                # The child's one-shot sends ride THIS permit (never a second ``E``), whether or not
                # persistent sessions are on.
                permit_token = worker_process.HOLDS_CHILD_PERMIT.set(True)
            return func(*args, **kwargs)
        finally:
            if permit_token is not None:
                worker_process.HOLDS_CHILD_PERMIT.reset(permit_token)
            if var is not None and token is not None:
                var.reset(token)
            if permit is not None:
                permit.release()

    return wrapper


@_scoped_legacy_child
def _run_one_brief(
    *,
    task_brief: str,
    persona: str,
    tool_allowlist: str,
    max_iterations: int,
    config: Any,
    parent_ctx: dict[str, Any],
    on_session_id: Callable[[str], None] | None = None,
    tree_deadline: float | None = None,
    span_closer: Callable[[], None] | None = None,
    background_task_id: str | None = None,
    rollup_cost_to_parent: bool = False,
    prebuilt_child: Any | None = None,
    child_dir: Any = None,
    contract: ChildContract | None = None,
) -> dict[str, Any]:
    """Resolve scope, build + run ONE child Mind, return its result dict (h4 shared helper).

    Used by ``delegate_task`` (single child) and ``delegate_parallel`` (one call per brief). The CALLER
    owns the depth check + parent_ctx resolution. ``_enter``/``_exit`` keep depth Context-local (each
    background/fan-out child runs under its own ``copy_context``), so sibling depth counters never
    clobber one another.

    SOFT-2871: BOTH callers now reach this through ``_launch_background_child``, on a detached thread
    that holds one of the parent session's background slots — there is no fan-out thread pool and no
    join any more. ``tree_deadline`` accordingly has only one meaning left: the cooperative wall-clock
    ceiling the child itself honours, shared by a fan-out's siblings. Nothing outside the child waits
    on it.

    """
    # Local imports to avoid a circular import (delegation -> agent -> tools -> delegation).
    from scigent.delegation.child_streams import child_spawn_hook_registered, notify_child_spawned

    if prebuilt_child is None and background_task_id is None and (refused := _depth.usage_refusal()) is not None:
        return refused  # inline / nested legacy child: admitted like any other (a background one was at launch)
    parent_tools: list[ToolSpec] = parent_ctx["parent_tools"]
    parent_session_id: str = parent_ctx["parent_session_id"]

    # Resolve the child's scope (persona vs allowlist) + identity — SYNCHRONOUS, side-effect-free. Extracted
    # to _resolve_child_scope so delegate_task's background path can validate BEFORE spawning the thread
    # (a malformed delegation errors immediately, not as a deferred ChildFinishedEvent). The background
    # thread re-runs this (cheap + idempotent), keeping _spawn_background_child's threading path unchanged.
    scope = _resolve_child_scope(
        persona=persona,
        tool_allowlist=tool_allowlist,
        parent_tools=parent_tools,
        parent_declared_tool_scope=parent_ctx.get("parent_declared_tool_scope"),
        config=config,
    )
    if "error" in scope:
        return scope["error"]
    child_tools = scope["child_tools"]
    child_agent_id = scope["child_agent_id"]
    child_manifest = scope["child_manifest"]
    child_advisory = scope["child_advisory"]
    tool_availability = {
        "unavailable_tools": scope["unavailable_tools"],
        "advisory": child_advisory,
    }

    # SOFT-2792: the ceiling is operator-owned config, the floor is the module constant. This is the
    # ONE clamp site — delegate_task (foreground AND background) and delegate_parallel (top-level AND
    # per-brief) all reach the child through this function, so both entry points resolve one ceiling
    # by construction. ``config.max_delegate_iterations`` is read directly, NOT via getattr-with-
    # default: a config object without the field is a programming error and must raise here rather
    # than silently restore a hard-coded ceiling.
    bounded = max(_CHILD_ITERATION_FLOOR, min(int(max_iterations), int(config.max_delegate_iterations)))

    # SOFT-2378/2464: hold the brief in a var so it's persisted verbatim (below) and restored on a
    # cold wake — a rehydrated delegate whose brief defaulted to "" loses its whole task framing.
    # Wave 2 (D): the prefix and the ScigentAgent construction live in two helpers so the fan-out
    # mint path (``_mint_fanout_child``) builds its row through the SAME construction site.
    dir_line = _child_dir_brief_line({"child_active_dir": child_dir}, str(child_agent_id))
    child_brief = _child_brief_prefix(
        parent_session_id, "\n\n".join(p for p in (child_advisory, dir_line) if p) or None
    )
    from scigent.state.db import get_state_db

    runtime_db = get_state_db()
    if prebuilt_child is not None:
        child = prebuilt_child
    else:
        child = _construct_child_agent(
            config=config,
            parent_session_id=parent_session_id,
            child_agent_id=child_agent_id,
            child_manifest=child_manifest,
            child_tools=child_tools,
            child_brief=child_brief,
            runtime_db=runtime_db,
        )
        if child_dir is not None or contract is not None:
            _bind_child_reach(runtime_db, str(child.session_id), child_dir, contract)

    # h7 (SOFT-1514): publish the child's session id to the caller (the fan-out join) BEFORE the
    # run — so a wedged/timed-out child can still be stamped from the join. session_id is set in
    # ScigentAgent.__init__, so it's available now. Best-effort.
    if on_session_id is not None:
        try:
            on_session_id(child.session_id)
        except Exception:  # noqa: BLE001 — never let the sink callback break a delegation
            pass

    # The web Agents panel is a read over the child's `sessions` row (`child_sessions` ->
    # `list_child_sessions(spawn_kind='delegate')`), and the row was just INSERTed by the constructor
    # above — so this is the earliest instant at which the panel could truthfully show the child.
    # Before this hook it could not hear about it: the only live push was the ACTIVITY-beat delta
    # (`session_host/activity.py::child_session_delta`), which fires on a `"starting"` beat — i.e. not
    # until the child's first LLM round-trip has produced a TOOL CALL. A child that thinks for 20s, or
    # answers with no tools at all, emitted nothing, so its card waited on the panel's 15s poll.
    #
    # Emitted HERE rather than at `_bind_child_stream_callbacks` (below, inside `claim_session_run`)
    # because everything between the two can be slow and none of it is a precondition for the row
    # being real: `_persist_delegate_runtime` writes, which is the delay this issue is about, not a
    # reason to keep hiding the row. Pushing early cannot create a stranded row; the 15s poll listed
    # exactly the same rows before.
    #
    # This is delegation's SOLE `ScigentAgent` construction site, so the notification cannot fire for a
    # non-delegate: the reviewer's spawn (`review/completion_cycle.py`, `agent.py::_run_reviewer`)
    # never reaches here, which is what keeps the reviewer's session-row-less wave off the panel by
    # construction — the same property `child_session_delta`'s `agent_id == "reviewer"` skip buys on
    # the beat rail. Inert and side-effect-free with no platform registered (the CLI and every headless
    # caller), and it never raises — see `notify_child_spawned`.
    # Registration FIRST, then a defaulted read — the order `_bind_child_stream_callbacks` uses and
    # for the same reason (see `child_streams_enabled`'s docstring): the seam's safety claim is that an
    # unregistered process evaluates NOTHING new, and a bare `child.session_id` here would break it.
    # Several delegation test doubles deliberately omit `session_id`, and an unswallowed AttributeError
    # at this line lands OUTSIDE `notify_child_spawned`'s `try` — taking down the delegation, the one
    # outcome every hook in this file is written to prevent. That regression shipped once already for
    # `child_stream_callbacks`; this is the same bug, caught in review rather than by CI.
    if prebuilt_child is None and child_spawn_hook_registered():
        _spawned_sid = getattr(child, "session_id", None)
        if _spawned_sid is not None:
            notify_child_spawned(_spawned_sid, parent_session_id, child_agent_id)

    # SOFT-3152: index the child OBJECT behind the Event the callback above just registered, so a stop
    # can latch `_interrupt_requested` and not only set the Event. Without it a stopped child sat
    # through its entire remaining tool batch — the mid-batch break reads that flag, and the flag was
    # only ever written by `ScigentAgent.interrupt()` on the object it was called on, which for a
    # delegated child is nobody. A no-op unless this child owns a registered Event (`bind_agent`
    # refuses to index an INLINE child against the host TURN's shared one).

    # SOFT-3017: a delegated child now STREAMS to its own session when a platform asked for it. The
    # `Callbacks.noop()` above is still the default (CLI, campaigns, every headless caller); the session host
    # registers a factory (`scigent/delegation/child_streams.py`) and gets live text, thinking and the
    # response-group acks on the CHILD's own SSE channel — the session its Agents-panel row links to,
    # which showed nothing but heartbeats for the whole delegation before this.
    #
    # Bind after construction because `session_id` does not exist until the row above is created. The
    # same helper is called after every accepted warm/cold `get_or_create_agent()` resume: release
    # retires the old closures, so a surviving warm object and a rehydrated no-op object both need a
    # fresh holder before their next run. The helper owns the feature guard and seed watermark.

    # h6 (SOFT-1514): delegation seatbelts on the child (loop-head checks in _kernel). Applies on ALL
    # paths (single / background / fan-out) since every one routes through here. Per-child wall-clock
    # deadline always; per-tree ceiling = the caller's shared batch deadline when given (fan-out), else
    # this child's own (single/background); cooperative cancel = the host's Event from the parent ctx
    # (shared by reference). The host is never reached here, so it stays unbounded.
    # SOFT-3071 #3: give the child its OWN stop Event, registered under its session id, so
    # `stop_delegation` can reach a BACKGROUND child whose spawning turn has already returned.
    # The shared `_cancel_event` above cannot serve that: it is the host TURN's Event, and
    # run_conversation mints a fresh one per turn, so a later stop would set an Event this child
    # never reads. Deregistered when the run returns (see the caller's finally).
    # obs0.5 (SOFT-1715): hand the child the enclosing turn's activity emitter carried across the
    # delegation hop (by reference, via copy_context — same mechanism as cancel_event above). This is
    # the SOLE ScigentAgent() construction site for delegation; every path (single / background /
    # fan-out) routes through _run_one_brief, and the background/fan-out copy_context() snapshots
    # replay _activity_var into the worker thread before this line reads it. Falls back to
    # NOOP_EMITTER when no turn set one. The _activity_emitter attr default lives in
    # ScigentAgent.__init__ (agent.py, owned elsewhere) — setting it on the instance here composes once
    # that lands and is harmless before then.
    # SOFT-3071 #3: gate the emitter on the child's stop Event. A cooperative stop is honored at the
    # next loop head, so between the request and that head the child can still finish a tool call —
    # and its beats would keep painting into the parent's transcript AFTER the user asked it to stop.
    # Fencing at the emitter (rather than at each emit site) covers every beat the child produces,
    # because this is delegation's SOLE ScigentAgent construction site.
    # obs3 (SOFT-1708): un-mute the child's TRACE by default — inherit the parent's trace_id
    # and nest the child's LLM spans under the parent's published span (the delegate_task tool
    # call, or the enclosing worker LLM call). config.mute_delegated_children re-mutes (opt-in):
    # the child mints its own orphan trace AND gets NOOP_EMITTER (no live beats) — pre-obs3.
    # obs (SOFT-2095/F3): a BACKGROUND child carries the host's deferred delegate_task span-closer so it
    # can release that (kept-open) span the moment its own agent span latches (run_conversation). None on
    # the synchronous path (the kernel closes that span inline) — this is only passed by
    # _spawn_background_child. Set regardless of mute: a muted child still cleanly closes the host span.
    # SOFT-2464: hand the child its owning gateway (opaque, threaded via parent_ctx) so a
    # worker-initiated delegate_task from THIS child (a nested delegation) can in turn retain its
    # own finished grandchild. None off a gateway (unit tests) — retention is then skipped.
    # SOFT-2707 nested-escalation rail: hand the child the EFFECTIVE unattended carried in parent_ctx
    # (the delegating parent's own _turn_unattended OR'd with what IT inherited — see agent.py's
    # set_parent_context call sites). A child's own _turn_unattended is always False (composed run),
    # so without this a nested heavy persona (root wake → host A → persona B) would see the immediate
    # parent's False and never escalate an exhausted completion cycle. Stored so that when THIS child
    # delegates further, it ORs this in turn. Default False = a true root host / attended chain.

    # The kernel reads ``self.config.max_iterations`` each ``run_conversation``, but config is
    # frozen — override the budget at the call site via the private child cap.
    child_session_id: str | None = None
    candidate_session_id = getattr(child, "session_id", None)
    if isinstance(candidate_session_id, str) and candidate_session_id:
        child_session_id = candidate_session_id
    try:
        _persist_delegate_runtime(
            child_session_id,
            tool_grant=[t.name for t in child_tools],
            brief=child_brief,
            bg_review_enabled=False,
            worker_model_override=getattr(child, "_worker_model_override", None),
            child_iteration_cap=bounded,
            background_task_id=background_task_id,
            rollup_cost_to_parent=rollup_cost_to_parent,
        )
    except Exception:  # noqa: BLE001 — best-effort; cold restore remains fail-closed
        logger.warning(
            "delegate runtime persistence failed for child %s; cold restore remains fail-closed",
            child_session_id,
            exc_info=True,
        )

    with claim_session_run(child_session_id or ""):
        stop_registry.bind_agent(child.session_id, child)
        _bind_child_stream_callbacks(child)
        child._child_deadline = time.monotonic() + float(config.delegate_child_timeout_s)
        if tree_deadline is not None:
            child._tree_deadline = tree_deadline
        elif config.max_delegation_tree_s > 0:
            child._tree_deadline = time.monotonic() + float(config.max_delegation_tree_s)
        # DL-2: the deadlines above are cooperative (loop head only); this makes them interrupt an
        # in-flight model turn. Cancelled by the background rail when the child's thread finishes.
        _arm_deadline_watchdog(child)
        child._cancel_event = parent_ctx.get("cancel_event")
        child._activity_emitter = _stop_fenced_emitter(  # type: ignore[attr-defined]
            current_activity_emitter(),
            child._cancel_event,  # type: ignore[attr-defined]
        )
        if getattr(config, "mute_delegated_children", False):
            from scigent.kernel.activity import NOOP_EMITTER

            child._activity_emitter = NOOP_EMITTER  # type: ignore[attr-defined]
        else:
            child._inherited_trace_id, child._delegation_parent_span_id = current_trace_context()  # type: ignore[attr-defined]
        child._delegation_span_closer = span_closer  # type: ignore[attr-defined]
        child._gateway = parent_ctx.get("gateway")  # type: ignore[attr-defined]
        child._delegation_unattended = bool(parent_ctx.get("parent_unattended", False))  # type: ignore[attr-defined]
        child._child_iteration_cap = bounded  # type: ignore[attr-defined]

        _enter()
        try:
            # SOFT-2479: the brief is composed by the parent host, not typed by a user. It routinely
            # quotes the methodology rules ("single-cell Wilcoxon ... is forbidden"), which the
            # polarity-blind entry gate cannot distinguish from a request for them. The parent's own
            # turn was gated; what this child RUNS is still gated at Layer 0 / Layer 1.
            try:
                result = child.run_conversation(
                    task_brief,
                    origin="composed",
                    human_present_to_answer=True,
                    user_message_authorized=False,
                )
            except SessionRunBusyError:
                raise
            except Exception as exc:  # noqa: BLE001 — L2 (SOFT-2139): NEVER let a child crash orphan its work
                # A child raised mid-run (a transient model fault that outlived the L1 router retries, an
                # unexpected tool error, a deadline). Before this, the exception propagated out and the whole
                # delegation crashed: the child was left status=NULL (read as "still running"), never retained
                # in the LRU, and every turn it HAD completed was orphaned. Instead: stamp it non-terminally
                # ``interrupted`` (resumable, partial work readable), retain it warm, and return a structured
                # failure the parent can act on (read the partial text, or resume_delegation to continue).
                interrupted = _handle_interrupted_child(
                    child,
                    exc,
                    persona=child_agent_id,
                    gateway=parent_ctx.get("gateway"),
                )
                return _deadline_outcome(interrupted, exc)
            finally:
                # SOFT-3116: end this round's response group on the child's SSE stream so its
                # per-turn replay buffer (if any) clears NOW, not at the eventual terminal chokepoint. Without
                # this the buffered text streamed by this round outlives the round itself — a parked delegate
                # keeps its round-1 buffer for the whole time it waits on a background run, and every subscribe
                # (session switch, refresh) replays it as a duplicate bubble alongside the /items projection.
                # Keeps the entry REGISTERED, so a subsequent wake's activity beats still route through it.
                # Guarded via `getattr` — a `_FakeChild` test double may not carry `session_id`, and a
                # missing attribute here is not a real error, symmetric with the h7 hook above.
                child_sid = getattr(child, "session_id", None)
                if child_sid is not None:
                    from scigent.delegation.child_streams import close_child_stream_round

                    close_child_stream_round(child_sid, through_turn_id=getattr(child, "_turn_id", None))
        finally:
            _exit()
            # SOFT-3071 #3: NOT unregistered here. `run_conversation` returning is not the end of the
            # child's life — `_run_completion_review` below re-drives this same warm child for up to
            # `_MAX_COMPLETION_ROUNDS` further full turns (heavy personas, minutes of real work, and
            # exactly the runs a user is most likely to want stopped). Dropping the entry at this point
            # left the child live, still reading its `_cancel_event`, and reported `unreachable` — a
            # stoppable child described as an orphan. Deregistration moved to the outermost exit below,
            # so it covers the review window and every early return through it.

    # SOFT-2707 (WU-C3): detect the async-background pending case BEFORE the completion-review hook.
    # A heavy persona that SUBMITTED a long-running job and parked returns a non-final "pending" text —
    # reviewing (and re-driving) THAT would double-submit the job and never review the REAL deliverable
    # (delivered later on the gateway wake path). So park it here and skip the hook entirely. The async-
    # background-run deliverable is reviewed on the wake path in a FOLLOW-UP (out of scope for this change —
    # the wake path is untouched here; this change only stops the broken behaviour).
    if _child_left_inflight_background_run(result.session_id):
        _stamp_and_retain_after_run(child, result, parent_ctx.get("gateway"))
        # Status-only envelope: no run_id, no raw child text (either could leak the child's internals).
        # The actual result is delivered later, via the gateway wake-completion hook → ChildFinishedEvent.
        return {
            "ok": True,
            "persona": child_agent_id,
            "child_session_id": result.session_id,
            "pending": True,
            "status": _PENDING_STATUS,
            "text": _PENDING_PARENT_TEXT,
            "tool_calls": [],
            "iterations_used": result.iterations_used,
            "cost_usd": result.cost_usd,
            "exit_reason": "pending_background",
            "tool_availability": tool_availability,
        }

    # SOFT-2707 (WU-B+D): between the child's finished (genuinely-terminal) result and terminal
    # stamping/envelope, run the completion-review cycle for a heavy persona. It may re-drive the WARM
    # child in-thread (same object, same session, tools intact), reassigning ``result`` to the FINAL
    # revised deliverable so the stamp/retain (below) + the envelope (built from ``result``) already use
    # it. Fail-open — on reviewer infra fault it returns the result with an ``unreviewed`` disposition.
    try:
        result, completion_review_raw = _run_completion_review(
            reviewer_enabled=config.reviewer_enabled,
            child=child,
            child_agent_id=child_agent_id,
            result=result,
            task_brief=task_brief,
            parent_session_id=parent_session_id,
            gateway=parent_ctx.get("gateway"),
            parent_unattended=bool(parent_ctx.get("parent_unattended", False)),
        )
        completion_review = _normalize_completion_review_outcome(completion_review_raw)
    except _CompletionRedriveInterrupted as interrupted:
        # DL-2: a revision turn cut by the deadline watchdog (re-armed by the re-drive's seatbelt
        # re-arm) ends on its deadline, exactly like the initial run.
        return _deadline_outcome(
            _handle_interrupted_child(
                child,
                interrupted.original,
                persona=child_agent_id,
                gateway=parent_ctx.get("gateway"),
            ),
            interrupted.original,
        )

    # Terminal bookkeeping (stamp + LRU retain). Pending was already handled + returned above, so this
    # normally never re-parks. A completion-review REVISION can itself submit a long-running job,
    # though, so honor the helper's pending signal here as well.
    reviewed_pending = _stamp_and_retain_after_run(child, result, parent_ctx.get("gateway"))
    if reviewed_pending:
        return {
            "ok": True,
            "persona": child_agent_id,
            "child_session_id": result.session_id,
            "pending": True,
            "status": _PENDING_STATUS,
            "text": _PENDING_PARENT_TEXT,
            "tool_calls": [],
            "iterations_used": result.iterations_used,
            "cost_usd": result.cost_usd,
            "exit_reason": "pending_background",
            "tool_availability": tool_availability,
            "completion_review": completion_review.to_dict(),
        }

    return {
        # SOFT-2616: derived from the exit reason, not hardcoded True — ``classify_exit`` is the single
        # classifier the renderer already uses, so "what counts as failure" cannot drift between the
        # tree view and this envelope. Timeouts stay ``ok: True`` (they bucket ``timeout``).
        "ok": classify_exit(result.exit_reason).delivered_ok,
        "persona": child_agent_id,
        "child_session_id": result.session_id,
        # The material review disposition is prepended so no-progress is never hidden from the parent.
        "text": _completion_review_text(result.text, completion_review),
        "tool_calls": result.tool_calls,
        "iterations_used": result.iterations_used,
        "cost_usd": result.cost_usd,
        "exit_reason": result.exit_reason,
        "artifact_manifest": _artifact_manifest_for_child(runtime_db, result.session_id),
        **_stopped_result_metadata(result.exit_reason, result.session_id),
        **_paused_result_metadata(result.session_id),
        "tool_availability": tool_availability,
        **_completion_review_metadata(completion_review),
    }


def _coerce_iterations(value: Any, fallback: int) -> int:
    """A brief's ``max_iterations`` as an int, falling back rather than raising (SOFT-2871)."""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback


#: The parent's view of a paused (parked) child: the one authored home of this model-facing hint.
_PAUSED_CHILD_HINT = (
    "This child is paused ({status}); its progress is saved and it does not resume on its own. "
    "Call resume_delegation with child_session_id {child} to continue it, or stop it."
)


def _paused_result_metadata(child_session_id: str | None) -> dict[str, Any]:
    """Envelope fields for a child whose row is parked (``paused_*``, e.g. its iteration budget ran
    out); empty otherwise. Read after the run, so it reflects the park the run itself wrote."""
    status = _child_parked_status(child_session_id)
    if status is None:
        return {}
    return {
        "status": status,
        "paused": True,
        "resumable": True,
        "hint": _PAUSED_CHILD_HINT.format(status=status, child=child_session_id),
    }


def _stopped_result_metadata(exit_reason: str | None, child_session_id: str | None) -> dict[str, Any]:
    """Envelope fields for a retrievable stopped child; empty for every ordinary outcome."""
    partial_result = partial_result_descriptor(exit_reason, child_session_id)
    if partial_result is None:
        return {}
    return {
        "status": "stopped",
        "stop_reason": exit_reason,
        "partial_result": partial_result,
    }


def _background_summary(result: dict[str, Any]) -> str:
    """One-line, human-facing summary of a finished background child for the narration block."""
    partial_result = partial_result_descriptor(result.get("exit_reason"), result.get("child_session_id"))
    stopped_suffix = ""
    if partial_result is not None:
        stopped_suffix = (
            f"; stopped ({result['exit_reason']}) — call "
            f"get_delegation_result with child_session_id {partial_result['child_session_id']} before re-delegating"
        )
    completion_review = result.get("completion_review")
    if isinstance(completion_review, Mapping):
        review_status = str(completion_review.get("status") or "")
        rejection_count = int(completion_review.get("rejection_count") or 0)
        intervention_count = int(completion_review.get("budget_interventions") or 0)
        if review_status in {"no_progress", "budget_exhausted", "round_cap"}:
            return (
                f"background completion review stopped: {review_status} after "
                f"{rejection_count} rejection(s); budget:intervention={intervention_count}; "
                f"last specialist result preserved{stopped_suffix}"
            )
        if review_status == "accepted" and intervention_count:
            return (
                f"background completion review accepted after budget:intervention={intervention_count}{stopped_suffix}"
            )
    if result.get("paused"):
        return f"background task paused — {result.get('hint') or result.get('status')}"
    if partial_result is not None:
        return (
            f"background task stopped — {result['exit_reason']}; "
            f"call get_delegation_result with child_session_id {partial_result['child_session_id']} before re-delegating"
        )
    if result.get("ok"):
        text = " ".join(str(result.get("text", "")).split())
        head = (text[:160] + "…") if len(text) > 160 else text
        return f"background task succeeded — {head}" if head else "background task succeeded."
    # SOFT-2616: fall back to ``exit_reason``. A child the kernel STOPPED comes back through
    # ``_run_one_brief``'s ordinary envelope — which carries ``exit_reason`` and no ``error`` key — so
    # keying only on ``error`` narrated "background task FAILED — unknown" and discarded the one fact
    # the user needs. The refusal PAYLOADS (a pre-spawn governance refusal) carry ``error`` instead,
    # so both shapes now name their reason.
    reason = result.get("error") or result.get("exit_reason") or "unknown"
    # SOFT-2844 (D2): a cancelled child is no longer ``ok`` (see classify_exit.delivered_ok), but it did not
    # FAIL either — something stopped it, usually the user. Naming that distinctly keeps the notice
    # honest in both directions: it no longer claims success, and it does not cry error at a
    # deliberate stop. Partial work is still retrievable via get_delegation_result.
    if is_stopped_exit_reason(result.get("exit_reason")):
        return f"background task STOPPED before finishing — {reason}"
    return f"background task FAILED — {reason}"


def _collapsed(text: str) -> str:
    """Whitespace-collapsed text — the ONE "is there content here?" convention (SOFT-3118 residual).

    ``runner._prepend_background_block`` gates its partial-work line on ``" ".join(t.split())``, so a
    producer that gates on raw truthiness disagrees with its own consumer about strings like
    ``"  \\n\\t "``: raw-truthy, collapsed-empty. That gap is not cosmetic — it decided which envelope
    key was carried and which fold branch a delivery reached, and a whitespace-only "hand-back" once
    routed a stop into the generic FAILED arm, which pastes the raw exception text at the user.
    """
    return " ".join(text.split())


def _carried_result_text(result: Mapping[str, Any]) -> str:
    """The child's own output on this envelope, whichever key carries it. "" when there is none.

    ``_handle_interrupted_child`` returns its salvaged text under ``partial_text`` and never sets
    ``text``, so reading ``text`` alone dropped the partial on EVERY interrupted delivery — the key it
    looked for does not exist on that envelope. Durable ``text`` still WINS when it has content: it is
    the completed-turn output, while ``partial_text`` is what one aborted read salvaged. The precedence
    is decided on the COLLAPSED value (see :func:`_collapsed`) so a whitespace-only ``text`` cannot
    shadow a real partial.
    """
    text = str(result.get("text", "") or "")
    if _collapsed(text):
        return text
    partial = str(result.get("partial_text", "") or "")
    return partial if _collapsed(partial) else ""


def _interrupted_delivery_error(result: Mapping[str, Any]) -> str | None:
    """The event's ``error`` field — the ROUTING token, not the human-facing reason (SOFT-3118 residual).

    ``runner._prepend_background_block`` renders "terminal: false / this child is resumable / resume
    this same child" off ``evt.error == _INTERRUPTED_DELIVERY_ERROR`` and nothing else, so a plain
    background ``delegate_task`` killed mid-run must carry it to get a resume affordance — its row is
    stamped non-terminally ``interrupted`` and ``resume_delegation`` serves it.

    **The discriminator is the STOP, never the presence of text.** A child that was stopped
    (a ``_STOPPED_EXIT_REASONS`` reason) reads as a stop, through ``_background_summary``'s STOPPED arm
    — routing it as "interrupted, resume this same child" would invite the host to re-drive a child the
    user deliberately stopped, and bury the hand-back behind a resume instruction. Everything else
    interrupted is a CRASH and keeps the token, because for a genuine crash the resume affordance is
    the whole point of stamping ``interrupted``.

    An earlier version also required the stop to be carrying text, which got both halves wrong: a stop
    that salvaged a *misleadingly partial* hand-back was silently flagged resumable, and a stop whose
    hand-back collapsed to whitespace fell into the generic FAILED arm and pasted the raw exception
    string at the user. A stop is a stop whether or not it salvaged anything.

    The human-facing reason is untouched: ``_background_summary`` still names the real exception
    (``StreamAborted: …``), which is what a reader needs and what the fold deliberately never narrates.
    """
    error = result.get("error")
    if str(result.get("status") or "") != _INTERRUPTED_STATUS or not result.get("child_session_id"):
        return error
    if is_stopped_exit_reason(result.get("exit_reason")):
        return None
    return _INTERRUPTED_DELIVERY_ERROR


def _child_finished_cost_usd(child_session_id: str, envelope_cost: float, db: Any | None) -> float:
    """Read authoritative child spend when the session is addressable; otherwise preserve delivery."""
    if not child_session_id:
        return envelope_cost
    try:
        if db is None:
            from scigent.state.db import get_state_db

            event_db = get_state_db()
        else:
            event_db = db
        if event_db.session_exists(child_session_id):
            return float(event_db.session_cost_usd(child_session_id))
    except Exception:  # noqa: BLE001 — spend telemetry cannot suppress terminal delivery
        logger.warning(
            "background child ledger cost read failed for session=%s; using envelope cost",
            child_session_id,
            exc_info=True,
        )
    return envelope_cost


def _emit_child_finished(
    *,
    task_id: str,
    parent_session_id: str,
    persona: str,
    result: dict[str, Any],
    completion_timing: Literal["ordinary", "late"] = "ordinary",
    db: Any | None = None,
    winddown_delivery: bool = False,
    winddown_generation: int | None = None,
    resolved_cost_usd: float | None = None,
) -> None:
    """Publish the ONE terminal ``ChildFinishedEvent`` for a background child (SOFT-2871).

    Extracted from ``_spawn_background_child``'s finally so BOTH background rails — single
    ``delegate_task`` and every ``delegate_parallel`` fan-out child — deliver through exactly one
    site. Before SOFT-2871 the fan-out had no publish site at all: its results existed only as the
    synchronous join's return value, so when the host-side 300 s tool-dispatch bound abandoned that
    join the children's completions were lost outright.

    Three behaviours are part of the contract and must stay here, not at the call sites:

    * A ``pending`` child (it submitted an async background run and parked) is NOT finished —
      suppress the terminal event. The gateway's wake-completion hook publishes it later, once the
      job resolves and the reawakened child produces its real result. Emitting now would fold a
      spurious "finished" (with no findings) into the parent's transcript and then a second,
      contradictory one at wake.
    * A child whose WIND-DOWN owns delivery (SOFT-3118) is not finished either, for the same reason
      one screen down: this call happens the instant its aborted run returns, which is before the
      hand-back turn is permitted to start, so what it would publish is a contentless
      "FAILED — StreamAborted: …" followed by nothing. ``_publish_winddown_handback`` passes
      ``winddown_delivery=True`` to deliver the real thing from the other side. The withheld call is
      STORED, not dropped: if that rail later declines (see ``_run_winddown_turn``), it replays this
      exact invocation — completion timing intact — so declining
      can never cost the host its one terminal event.
    * The publish is wrapped: a raising subscriber or a pydantic validation error must never crash
      the daemon thread. By the time this is called the slot is already freed, so the worst case is
      losing this one task's narration.
    """
    from scigent.delegation.child_events import CHILD_FINISHED, ChildFinishedEvent

    if result.get("pending"):
        logger.debug("background child task=%s parked awaiting a background run — deferring delivery", task_id)
        return
    child_sid = str(result.get("child_session_id") or "")
    if child_sid and not winddown_delivery and _child_parked_status(child_sid) is not None:
        # Throttling plan B.3: a run the park stopped is not finished. Its parent resumes it
        # (``resume_delegation``), which returns the real outcome; a "finished" event now would wake
        # the parent on a stopped run and is not what the child produced.
        logger.info("background child task=%s (%s) is parked; no finished event", task_id, child_sid)
        return
    if not winddown_delivery and child_sid:

        def _replay() -> None:
            _emit_child_finished(
                task_id=task_id,
                parent_session_id=parent_session_id,
                persona=persona,
                result=result,
                completion_timing=completion_timing,
                db=db,
                winddown_delivery=True,
                winddown_generation=winddown_generation,
                resolved_cost_usd=resolved_cost_usd,
            )

        if _withhold_for_winddown(child_sid, _replay, generation=winddown_generation):
            logger.debug(
                "background child task=%s (session %s) is winding down — its hand-back rail owns delivery",
                task_id,
                child_sid,
            )
            return
    try:
        partial_result = partial_result_descriptor(result.get("exit_reason"), result.get("child_session_id"))
        # SOFT-3118 residual: `_handle_interrupted_child` returns the child's salvaged text under
        # `partial_text` and never sets `text` — see `_carried_result_text` for the precedence.
        result_text = "" if partial_result is not None else _carried_result_text(result)
        event_cost = (
            resolved_cost_usd
            if resolved_cost_usd is not None
            else _child_finished_cost_usd(
                child_sid,
                float(result.get("cost_usd", 0.0) or 0.0),
                db,
            )
        )
        artifact_manifest = result.get("artifact_manifest")
        if not isinstance(artifact_manifest, Mapping) and child_sid:
            if db is None:
                from scigent.state.db import get_state_db

                db = get_state_db()
            artifact_manifest = _artifact_manifest_for_child(db, child_sid)
        CHILD_FINISHED.publish_with_adoption_receipt(
            ChildFinishedEvent(
                background_task_id=task_id,
                parent_session_id=parent_session_id,
                child_session_id=result.get("child_session_id"),
                persona=str(result.get("persona") or persona or "delegated_worker"),
                ok=bool(result.get("ok")),
                summary=_background_summary(result),
                # FULL output, carried intact; the gateway folds only a ≤160-char gist (full text via
                # get_delegation_result).
                result_text=result_text,
                exit_reason=result.get("exit_reason"),
                cost_usd=event_cost,
                error=_interrupted_delivery_error(result) if partial_result is None else None,
                stop_reason=result.get("exit_reason") if partial_result is not None else None,
                partial_result_retrievable=partial_result is not None,
                completion_timing=completion_timing,
                artifact_manifest=dict(artifact_manifest) if isinstance(artifact_manifest, Mapping) else None,
            )
        )
    except Exception:  # noqa: BLE001 — slot already freed; never crash the bg thread on emit
        logger.exception("background child emit failed for task=%s", task_id)


def _log_child_cost_rollup(parent_session_id: str, cost_usd: float) -> None:
    """Roll one finished public delegate child's spend into its immediate parent's ledger.

    Child cost is logged under the child's own session, which the parent's resource governor cannot
    see (``session_cost_usd`` is per-session). Public ``delegate_task`` and ``delegate_parallel``
    therefore write one rollup per completed child. The compatibility row keeps ``role="fanout"``,
    so ``session_cost_usd_direct`` excludes it and analytics that add parent-direct + per-child spend
    still do not double-count.

    Foreground ``delegate_task`` writes before returning. Background work remains inherently lagged:
    the parent learns the spend only when the child lands (or when a parked child completes at wake),
    so it can briefly keep spending against a stale total while the child is still running.
    """
    if cost_usd <= 0:
        return
    try:
        from scigent.state.db import get_state_db

        get_state_db().log_cost(
            session_id=parent_session_id,
            turn_id=None,
            provider="delegation",
            role="fanout",
            model="-",
            input_tokens=0,
            output_tokens=0,
            cache_read_tokens=0,
            cache_create_tokens=0,
            usd=cost_usd,
        )
    except Exception:  # noqa: BLE001 — cost rollup is best-effort; never break a child's delivery
        logger.debug("fan-out cost rollup failed for session=%s", parent_session_id, exc_info=True)


def _launch_background_child(
    *,
    task_id: str,
    task_brief: str,
    persona: str,
    tool_allowlist: str,
    max_iterations: int,
    config: Any,
    parent_ctx: dict[str, Any],
    tree_deadline: float | None = None,
    rollup_cost_to_parent: bool = False,
    prebuilt_child: Any | None = None,
    child_dir: Any = None,
    contract: ChildContract | None = None,
) -> dict[str, Any]:
    """Launch ONE child Mind on a detached thread and return a handle immediately (SOFT-2871).

    The single background rail, shared by ``delegate_task``'s background arm (via
    ``_spawn_background_child``) and by every ``delegate_parallel`` fan-out child. See
    ``_spawn_background_child`` for the full contract; the two extra knobs here are:

    ``task_id``
        Supplied by the CALLER, never derived. A fan-out MUST hand every sibling its own
        ``uuid4`` — the gateway's pending-children drain dedups by FIELD EQUALITY, so two siblings
        that fail identically under a shared batch id would collapse into a single narration.
    ``tree_deadline``
        The shared cooperative wall-clock ceiling handed to every sibling of one fan-out
        (h6/SOFT-2103). It bounds the CHILDREN, not any join — there is no join any more.
    ``rollup_cost_to_parent``
        Log this child's spend under the host session when it lands (see
        ``_log_child_cost_rollup``). Public single-child and fan-out callers opt in explicitly.
    """
    if prebuilt_child is None and (refused := _depth.usage_refusal()) is not None:
        return refused  # plan B.2: soft / hard usage admits no new child on the legacy rail either
    parent_session_id = str(parent_ctx["parent_session_id"])
    # SOFT-2844 (D4) + SOFT-2871: this SESSION's slots, not a process-wide pool. QUEUE, don't refuse —
    # the slot is acquired on the CHILD's own thread (below), so a fan-out wider than the cap still
    # launches every brief and the host thread never waits. Only the per-session QUEUE has a hard bound,
    # so an over-wide request is refused synchronously rather than after N threads already exist. The
    # seat reservation and the pool fetch happen under ONE lock (``_BG_POOL.admit``) — a
    # review found that splitting them let a pool be discarded in the gap, doubling the effective cap.
    sem = _BG_POOL.admit(parent_session_id, config.max_background_delegates)
    if sem is None:
        refusal = {
            "ok": False,
            "error": "background_capacity_full",
            "max_background_delegates": config.max_background_delegates,
            "max_queued": _BG_MAX_QUEUED_PER_SESSION,
            "hint": (
                "This session already has the maximum number of background delegations running AND queued; "
                "await some before starting more."
            ),
        }
        return refusal
    # SOFT-2871 review (Q2): the process-wide ceiling over the per-session pool. Resolved here on the host
    # thread (cheap, lock-guarded), ACQUIRED on the child thread below after the session slot.
    global_sem = _BG_POOL.global_ceiling(config.max_total_background_delegates)

    # SOFT-2844 (D3): the outer reap must NEVER beat the child's own seatbelt. Both used to be exactly
    # `delegate_child_timeout_s`, so they raced — and when the join won, the failure dict carried no
    # `child_session_id`, leaving the child's real session row and partial transcript unreachable by
    # `get_delegation_result`. The grace margin makes the child's in-kernel deadline (armed with the same
    # value in `_run_one_brief`) the one that fires first on every ordinary slow child, so this join is
    # back to being what it was meant to be: a backstop for a thread that is genuinely wedged.
    timeout_s = config.delegate_child_timeout_s + _BG_JOIN_GRACE_S
    # SOFT-2844 (D1): a FRESH cancel Event owned by this child — never the parent's turn-scoped one.
    # Registered for the lifetime of the child so an explicit tree-cancel can still reach it.
    child_cancel = threading.Event()
    _BG_POOL.register_child(parent_session_id, child_cancel)
    # The child reads its cancel Event out of parent_ctx (`_run_one_brief`), so override that ONE key
    # for this detached child. A shallow copy: every other entry (parent_session_id, parent_tools, the
    # emitter) is shared with the host exactly as before.
    bg_parent_ctx = {**parent_ctx, "cancel_event": child_cancel}
    # obs (SOFT-2095/F3): grab the deferred delegate_task span-closer the kernel published at dispatch.
    # The kernel kept its tool span OPEN (skipped the inline close) so this detached child can nest under
    # it; we close it in the finally once the child has finished. Read NOW (host thread, ContextVar valid).
    span_closer = current_delegation_span_closer()
    # Capture the host turn's context NOW (parent-ctx/depth ContextVars are valid here) and replay it in the
    # inner worker thread — a bare Thread does NOT inherit contextvars (same reason h4 copy_contexts per child).
    child_ctx = contextvars.copy_context()

    # SOFT-2844 (D3): the child's session id, captured the moment its agent is built. Written on the
    # worker thread, read on the reaping thread after join() returns, so it takes the lock.
    seen_session_id: dict[str, str] = {}
    seen_delivery_generation: dict[str, int] = {}
    seen_session_lock = threading.Lock()

    def _record_session_id(child_session_id: str) -> None:
        generation = _start_winddown_delivery_generation(child_session_id)
        with seen_session_lock:
            seen_session_id["id"] = child_session_id
            seen_delivery_generation["id"] = generation
        # SOFT-3071 #3: index THIS child's cancel Event by its session id. SOFT-2844 (D1) already
        # gives a background child its own Event and registers it under the PARENT id, which powers
        # "cancel every child of this host" — but not "stop THAT child", which is what a user asking
        # to stop one delegation means. Same Event, second key; no second Event and no second
        # lifecycle. This is also the moment the sid first exists, so it is the earliest a
        # by-id stop can become possible.
        stop_registry.register(child_session_id, child_cancel)

    def _run_and_emit() -> None:
        result: dict[str, Any] = {"ok": False, "error": "child_no_result"}
        completion_timing: Literal["ordinary", "late"] = "ordinary"
        # DL-3: set when the join timed out with the worker still alive; its releases then wait for it.
        reaped_worker: threading.Thread | None = None
        # SOFT-2871: wait here, off the host thread, for one of this session's slots.
        sem.acquire()
        _BG_POOL.note_slot_acquired(parent_session_id)
        _BG_POOL.release_queue_seat(parent_session_id)
        global_held = False
        try:
            # A cancel can land while a launch is still QUEUED (the child has no agent yet, so nothing
            # reads its Event). Honour it before spending a slot: starting a child the user already
            # cancelled would burn budget and then narrate a stop nobody is waiting for. Checked BEFORE
            # the global acquire so a cancelled-while-queued child never consumes a process-wide slot.
            if child_cancel.is_set():
                result = {"ok": False, "error": "cancelled", "exit_reason": "cancelled"}
                return
            # SOFT-2871 review (Q2): the process-wide ceiling. Acquire AFTER the session slot (consistent
            # session→global order everywhere → no cross-resource deadlock) and only for a child that will
            # actually run; released in the finally iff taken.
            global_sem.acquire()
            global_held = True
            box: dict[str, Any] = {}

            def _work() -> None:
                try:
                    _work_body()
                finally:
                    # DL-2: the child's run is over; its deadline watchdog has nothing left to abort.
                    with seen_session_lock:
                        _cancel_deadline_watchdog(seen_session_id.get("id"))

            def _work_body() -> None:
                try:
                    box["result"] = _run_one_brief(
                        task_brief=task_brief,
                        persona=persona,
                        tool_allowlist=tool_allowlist,
                        max_iterations=max_iterations,
                        config=config,
                        parent_ctx=bg_parent_ctx,  # SOFT-2844 (D1): carries this child's OWN cancel Event
                        # SOFT-2844 (D3): record the child's session id the moment its agent exists, so
                        # the timeout branch below can still hand back a usable handle. delegate_parallel
                        # already used this callback for exactly this reason; the background path did not.
                        on_session_id=_record_session_id,
                        # obs SOFT-2095/F3: the child releases the host's kept-open delegate_task span the
                        # moment its own agent span latches (run_conversation); the finally below is a fallback.
                        span_closer=span_closer,
                        # SOFT-2464: carry the bg handle so a PARKED child's eventual deferred
                        # ChildFinishedEvent reuses it (correlates with this task's initial narration).
                        background_task_id=task_id,
                        # h6/SOFT-2103: the ONE cooperative tree ceiling shared by a fan-out's siblings
                        # (None for a single background delegate_task — nothing to share it with).
                        tree_deadline=tree_deadline,
                        # SOFT-2871 review: persisted into delegate_runtime so a PARKED child's
                        # wake-completion hook can roll its post-wake cost up to the parent (fan-out only).
                        rollup_cost_to_parent=rollup_cost_to_parent,
                        # Wave 2 (Q-11 fallback): a pre-minted in-host row runs on this rail as-is.
                        **({"prebuilt_child": prebuilt_child} if prebuilt_child is not None else {}),
                        **({"child_dir": child_dir} if child_dir is not None else {}),
                        **({"contract": contract} if contract is not None else {}),
                    )
                except SessionRunBusyError as exc:
                    box["result"] = {
                        "ok": False,
                        "error": exc.code,
                        "child_session_id": exc.session_id,
                    }
                except Exception as exc:  # noqa: BLE001 — record it; the host still hears back
                    box["result"] = {"ok": False, "error": "child_raised", "detail": repr(exc)[:200]}

            worker = threading.Thread(
                target=child_ctx.run, args=(_work,), name=f"scigent-bg-child-{task_id}", daemon=True
            )
            worker.start()
            worker.join(timeout=timeout_s)
            # DL-3: decide the outcome from ONE snapshot taken BEFORE any teardown. The stop below
            # really ends the child's turn now (MD-1), and its interrupted handler publishes
            # box["result"] while the stop is still running — read afterwards, a timeout would be
            # reported (and stamped) as a resumable interrupted child.
            timed_out = worker.is_alive()
            published = box.get("result")
            with seen_session_lock:
                child_sid = seen_session_id.get("id")
            if published is not None:
                # Generic background work keeps the SOFT-2844 D3 backstop: a published result is
                # salvageable without adding an unbounded join to a worker Python cannot cancel.
                result = published
                if timed_out:
                    reaped_worker = worker  # only finishing up; its holds still wait for the thread
            else:
                # SOFT-2844 (D3): carry the child's session id into the FAILURE dicts. Without it
                # ChildFinishedEvent.child_session_id is None, the narration block prints no
                # `child_session_id:` line, and the child's real session row + partial transcript — both
                # of which exist and are durable — become unreachable, since get_delegation_result needs
                # exactly that key. The work was never lost; only the handle to it was.
                result = {"ok": False, "error": "child_timeout" if timed_out else "child_no_result"}
                if child_sid:
                    result["child_session_id"] = child_sid
            if timed_out and published is None:
                # DL-3: the reap is a STOP, not an abandonment. Stamp the timeout FIRST (the outcome
                # CAS: first terminal write wins, so the child's own interrupted / completed stamps
                # racing the teardown below all lose), then tear the wedged child down (cooperative
                # Event + in-flight model abort, NOT a durable user-stop marker) and keep everything
                # that lets a stop reach it held until its thread actually exits (handed to the
                # watcher below).
                reaped_worker = worker
                _stamp_child_outcome(child_sid, status="timeout", exit_reason="child_timeout")
                child_cancel.set()
                if child_sid:
                    try:
                        stop_child_execution(child_sid, user_requested=False)
                    except Exception:  # noqa: BLE001 — the reap must still report the timeout
                        logger.warning("delegation: stop on reap failed for %s", child_sid, exc_info=True)
        finally:

            def _release_child_holds() -> None:
                # SOFT-3071 #3: the child's run is over HERE — after `_run_one_brief` returned, which
                # means after the completion-review re-drive it performs internally. Deregistering any
                # earlier described a live, stoppable child as an orphan. Keyed on the sid the rail
                # recorded, so a child that never got far enough to publish one is simply absent.
                if seen_session_id.get("id"):
                    stop_registry.unregister(str(seen_session_id["id"]))
                # SOFT-2871 review (Q2): release the process-wide slot FIRST (reverse of acquire order),
                # iff this child actually took one (a cancelled-while-queued child returns before it).
                if global_held:
                    global_sem.release()
                # SOFT-2844 (D4) / SOFT-2871: give the slot back and reclaim this session's pool once
                # nothing holds or wants one, so a long-lived process doesn't accumulate a semaphore per
                # session ever seen — without stranding a queued sibling.
                _BG_POOL.release_slot(parent_session_id, sem)
                # SOFT-2844 (D1): this child is no longer cancellable — drop its Event so a later
                # tree-cancel doesn't walk a dead entry, and so the registry can't grow without bound.
                _BG_POOL.unregister_child(parent_session_id, child_cancel)

            # h7 (SOFT-1514) / SOFT-2826 §B.1, moved here by SOFT-2871: stamp a child the RAIL had to reap.
            #
            # `_run_one_brief` stamps its own terminal outcomes, but a child that wedged or raised never
            # got that far — it is stamped by whoever reaped it. That used to be `delegate_parallel`'s
            # join, via `_stamp_from_sink`; with the join gone the reaper is this finally, which is also
            # the right place for it, because it now covers background `delegate_task` children too (they
            # were never stamped at all — a real pre-existing gap this unification closes). Without it a
            # reaped child's row stays `active` forever and the tool spans it abandoned haunt the HOST's
            # transcript as permanent spinners.
            #
            # Only reap-classified failures: anything `_run_one_brief` produced has already stamped
            # itself, and re-stamping would be last-write-wins over a more accurate reason.
            _reap_stamp = {"child_timeout": "timeout", "child_raised": "error", "child_no_result": "error"}.get(
                str(result.get("error") or "")
            )
            if _reap_stamp is not None:
                with seen_session_lock:
                    _reaped_sid = result.get("child_session_id") or seen_session_id.get("id")
                _stamp_child_outcome(_reaped_sid, status=_reap_stamp, exit_reason=str(result.get("error")))
            # Release FIRST, then emit — so a subscriber raising or a pydantic validation error can never
            # leave the slot held. Slot freed on every terminal path. The emit is itself wrapped so a
            # malformed result can't crash this daemon thread with an unhandled exception (the slot is
            # already freed; we'd only lose this one task's narration).
            #
            # DL-3: EXCEPT for a reaped child whose thread is still alive. Its slot, its process-wide
            # permit, its stop-registry entry and its cancel Event stay held until the thread really
            # exits (a watcher joins it), so capacity is not double-booked and a stop can still reach
            # it; the timeout is still reported promptly below.
            if reaped_worker is not None and reaped_worker.is_alive():
                _hand_off_reaped_child_releases(reaped_worker, _release_child_holds, task_id=task_id)
            else:
                _release_child_holds()
            # obs (SOFT-2095/F3): FALLBACK close of the host-side delegate_task span. Normally the child
            # already released it the moment its agent span latched (run_conversation); the closer is
            # one-shot, so this is a no-op then. It only does real work when the child never emitted an agent
            # span (telemetry off / early return / raise), so the kept-open span still closes here rather
            # than leaking. Best-effort — a telemetry failure must never crash this daemon thread.
            if span_closer is not None:
                try:
                    span_closer()
                except Exception:  # noqa: BLE001 — telemetry must never break the background child
                    logger.debug("delegate_task span-closer fallback failed for task=%s", task_id, exc_info=True)
            # The host governor's view of this child's spend, one row at landing time. Before the emit,
            # so a raising subscriber cannot skip it. Resolve the inclusive child ledger once and share
            # that authoritative amount with both the rollup and ChildFinishedEvent.
            #
            # SOFT-2871 review (BLOCKING): skip the rollup for a PARKED result. A parked child's envelope
            # carries only its park-time cost, and its real spend is rolled up later by the gateway
            # wake-completion hook (which reads the child's full ledger). Rolling up here too would book
            # the parent `2×park + wake` — double-counting on a spend control. The `pending` guard mirrors
            # `_emit_child_finished`'s own suppression: a parked child defers BOTH its event and its rollup.
            resolved_cost_usd: float | None = None
            if not result.get("pending"):
                resolved_cost_usd = _child_finished_cost_usd(
                    str(result.get("child_session_id") or ""),
                    float(result.get("cost_usd", 0.0) or 0.0),
                    db=None,
                )
                if rollup_cost_to_parent:
                    _log_child_cost_rollup(parent_session_id, resolved_cost_usd)
            # The ONE terminal delivery, shared with the fan-out rail (pending-suppression + the
            # never-raise wrapper live inside it).
            _emit_child_finished(
                task_id=task_id,
                parent_session_id=parent_session_id,
                persona=persona,
                result=result,
                completion_timing=completion_timing,
                winddown_generation=seen_delivery_generation.get("id"),
                resolved_cost_usd=resolved_cost_usd,
            )

    try:
        threading.Thread(target=_run_and_emit, name=f"scigent-bg-{task_id}", daemon=True).start()
    except Exception as exc:  # noqa: BLE001 — ANY launch failure (OS thread exhaustion etc.) must not leak
        # SOFT-2871: no SLOT was taken on this thread (the child's own thread acquires it), so unwind the
        # QUEUE SEAT instead — releasing a slot here would over-release the semaphore.
        _BG_POOL.release_queue_seat(parent_session_id)
        # SOFT-2844 (D1): the child was registered before the thread was started, so unwind that here
        # too — `_run_and_emit`'s finally never runs when the thread never started.
        _BG_POOL.unregister_child(parent_session_id, child_cancel)
        return {"ok": False, "error": "background_spawn_failed", "detail": repr(exc)[:200]}
    return {"ok": True, "background": True, "background_task_id": task_id, "status": "running"}


# DL-3: how long the reap watcher waits for a reaped child's thread before giving up on it. After the
# reap's stop the thread should exit within one interrupt round-trip; this bound only stops a truly
# wedged thread from holding a background slot forever. Module-level so a test can shorten it.
_BG_REAP_WATCH_S = 900.0


def _hand_off_reaped_child_releases(worker: threading.Thread, release: Callable[[], None], *, task_id: str) -> None:
    """DL-3: run ``release`` once ``worker`` exits (bounded by :data:`_BG_REAP_WATCH_S`), off-thread.

    If the thread outlives the bound, the leak is logged and the holds are released anyway: a slot
    pinned forever by an unkillable thread is worse than one over-committed slot. Never raises.
    """

    def _watch() -> None:
        try:
            worker.join(timeout=_BG_REAP_WATCH_S)
            if worker.is_alive():
                logger.warning(
                    "delegation: reaped background child %s still running %.0fs after its stop; "
                    "releasing its slot anyway (leaked thread)",
                    task_id,
                    _BG_REAP_WATCH_S,
                )
        finally:
            try:
                release()
            except Exception:  # noqa: BLE001 — a daemon watcher must never die noisily
                logger.warning("delegation: reap release failed for task=%s", task_id, exc_info=True)

    try:
        threading.Thread(target=_watch, name=f"scigent-bg-reap-{task_id}", daemon=True).start()
    except Exception:  # noqa: BLE001 — no watcher thread: release now rather than leak the slot
        logger.warning("delegation: could not start reap watcher for task=%s", task_id, exc_info=True)
        release()


def _spawn_background_child(
    *,
    task_brief: str,
    persona: str,
    tool_allowlist: str,
    max_iterations: int,
    config: Any,
    parent_ctx: dict[str, Any],
    tree_deadline: float | None = None,
    rollup_cost_to_parent: bool = False,
    child_dir: Any = None,
    contract: ChildContract | None = None,
) -> dict[str, Any]:
    """Launch a child Mind on a background thread; return a handle IMMEDIATELY (h8, SOFT-1514).

    Pure push: the result is delivered later via ``CHILD_FINISHED`` -> the gateway/daemon wake rail,
    never returned here. Bounded by this SESSION's ``max_background_delegates`` pool; over capacity
    the launch QUEUES (bounded by ``_BG_MAX_QUEUED_PER_SESSION``) rather than refusing. Host-only is
    enforced by the caller. The slot is freed on EVERY terminal path (success/raise/timeout/
    shaping-raise) via a finally, and on a failed thread start via the launcher's try/except — a
    wedged or odd child can never permanently leak one of the few background slots. A wedged child is
    reaped as ``child_timeout``; the orphaned inner thread runs on (Python can't cancel it — the same
    accepted gap as h4, SOFT-1368).

    SOFT-2871 turned the body into ``_launch_background_child``, which ``delegate_parallel`` now
    shares; this stays as the single-child entry point that mints the task id, so ``delegate_task``'s
    external contract is untouched.
    """
    return _launch_background_child(
        task_id=uuid.uuid4().hex[:12],
        task_brief=task_brief,
        persona=persona,
        tool_allowlist=tool_allowlist,
        max_iterations=max_iterations,
        config=config,
        parent_ctx=parent_ctx,
        tree_deadline=tree_deadline,
        rollup_cost_to_parent=rollup_cost_to_parent,
        **({"child_dir": child_dir} if child_dir is not None else {}),
        **({"contract": contract} if contract is not None else {}),
    )


# ================================================================================================
# Wave 2 (workstream D): spawn-path routing for the fan-out process B and the Q-11 in-host child.
#
# Everything below is reached ONLY when ``SCIGENT_FANOUT_MODE != legacy`` (``delegate_parallel``)
# or ``SCIGENT_FANOUT_SINGLE`` + ``SCIGENT_PERSISTENT_SESSIONS`` (``delegate_task``). With every flag
# off no function here is called and ``delegate_parallel`` / ``delegate_task`` behave exactly as in
# wave 1 (``tests/spawn_fanout/test_flags_off.py``). Contract: scigent/delegation/WAVE2_INTERFACES.md
# §5.D and plan §3.2.0.
# ================================================================================================

#: R3 (plan §3.2.0): tools whose handler can park the calling child on ``awaiting_background``
#: (``_PENDING_STATUS``). A child holding one cannot run inside B until Phase 5.5 (``fanout_park``).
_PARK_CAPABLE_TOOLS: frozenset[str] = frozenset({"run_script"})

#: The MCP tool-name prefix of the one scigent server inside B / the live host (plan §3.2.3).
_SCIGENT_MCP_PREFIX = "mcp__scigent_tools__"

#: ``resume_delegation`` on a fan-out / in-host child before Phase 5.4 (WAVE2 §8 OQ-4).
_RESUME_NOT_SUPPORTED_FOR_FANOUT = "resume_not_supported_for_fanout"

#: Handle statuses B returns for a child it finalized at submit (over the queue bounds, plan §3.2.5):
#: the caller reports them as refusals (``FanoutSupervisor.submit`` docstring).
FANOUT_REFUSED_TASK_STATUSES = frozenset({"fanout_capacity_timeout", "fanout_dispatch_failed"})

#: The CLI's built-in fork subagent type (always offered by the CLI; plan §3.2.3). Only an
#: ``inherit`` brief dispatches it; the gate denies it for every other brief.
FORK_SUBAGENT_TYPE = "fork"


@dataclass(frozen=True)
class BriefRoute:
    """Where one ``delegate_parallel`` brief runs, and which rule of plan §3.2.0 decided it."""

    brief_index: int
    route: Literal["legacy", "fanout"]
    rule: Literal["R0", "R1", "R2", "R3", "R4"]
    context: Literal["fresh", "inherit"]


class _FanoutMintRefused(Exception):
    """A B-routed brief could not be minted; ``payload`` is its ``refusals`` entry (no compute ran)."""

    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__(str(payload.get("error")))
        self.payload = payload


def _brief_context(brief: Mapping[str, Any]) -> Literal["fresh", "inherit"]:
    """The brief's requested context. Only the exact string ``"inherit"`` asks for A's history."""
    return "inherit" if brief.get("context") == "inherit" else "fresh"


def _persona_requires_review(manifest: Any, config: Any) -> bool:
    """R2: the persona's completion-review cycle would run on the legacy rail (``_run_completion_review``
    fires only for ``post_exec`` personas and only when the reviewer is enabled)."""
    return bool(getattr(config, "reviewer_enabled", False)) and "post_exec" in getattr(manifest, "review_gates", ())


def _scope_can_park(scope: Mapping[str, Any]) -> bool:
    """R3: the resolved child scope intersects the park-capable tool set."""
    names = {getattr(t, "name", None) for t in scope.get("child_tools") or ()}
    return bool(names & _PARK_CAPABLE_TOOLS)


def route_brief(
    brief: Mapping[str, Any],
    *,
    scope: Mapping[str, Any],
    config: ScigentConfig,
    persona_manifest: Any | None,
    brief_index: int = 0,
) -> BriefRoute:
    """Plan §3.2.0 routing predicate for ONE ``delegate_parallel`` brief. Pure.

    R0 ``fanout_mode=legacy`` → legacy | (R1 is retired and unused) |
    R2 completion-review persona and not ``fanout_review`` → legacy | R3 scope ∩ park-capable tools
    and not ``fanout_park`` → legacy | R4 → fan-out. ``brief_index`` is additive (the pinned
    signature left the index to the caller; :class:`BriefRoute` carries it)."""
    context = _brief_context(brief)
    if getattr(config, "fanout_mode", "legacy") == "legacy":
        return BriefRoute(brief_index, "legacy", "R0", context)
    if _persona_requires_review(persona_manifest, config) and not getattr(config, "fanout_review", False):
        return BriefRoute(brief_index, "legacy", "R2", context)
    if _scope_can_park(scope) and not getattr(config, "fanout_park", False):
        return BriefRoute(brief_index, "legacy", "R3", context)
    return BriefRoute(brief_index, "fanout", "R4", context)


def _live_host_session(host_session_id: str) -> Any | None:
    """The host's live ``LiveSession`` if the persistent manager exists and holds a live one. Never
    creates the manager (a flags-off process must not grow a loop thread from a read)."""
    try:
        from scigent.model.providers import worker_process

        current = getattr(worker_process, "current_manager", None)
        manager = current() if callable(current) else getattr(worker_process, "_MANAGER", None)
        if manager is None:
            return None
        live = manager.get(host_session_id)
    except Exception:  # noqa: BLE001 — a failed probe means "no live host": route legacy
        logger.debug("live host probe failed for %s", host_session_id, exc_info=True)
        return None
    if live is None:
        return None
    alive = getattr(live, "alive", True)
    if callable(alive):
        alive = alive()
    return live if alive else None


def route_single_delegate(
    *,
    background: bool,
    persona: str,
    scope: Mapping[str, Any],
    config: ScigentConfig,
    host_session_id: str,
) -> Literal["legacy", "in_host"]:
    """Q-11 routing for one ``delegate_task``: ``in_host`` iff background, ``SCIGENT_FANOUT_SINGLE`` (+
    persistent sessions), a live host ``LiveSession`` exists, and R2–R3 pass. ``persona`` is part of
    the pinned signature; the manifest it resolved to is ``scope["child_manifest"]``."""
    from scigent.delegation.fanout import in_host_single_enabled

    if not background or not in_host_single_enabled(config):
        return "legacy"
    if _persona_requires_review(scope.get("child_manifest"), config) and not config.fanout_review:
        return "legacy"
    if _scope_can_park(scope) and not config.fanout_park:
        return "legacy"
    live = _live_host_session(host_session_id)
    if live is None:
        return "legacy"
    # The host process must carry this persona's definition (registered at its spawn, WAVE2 §6.1
    # step 1); otherwise its Agent call could never be dispatched and the brief would only wait for
    # the end-of-turn fallback.
    from scigent.delegation.agent_defs import agent_type_name

    agents = getattr(getattr(live, "options", None), "agents", None) or {}
    if agent_type_name(persona) not in agents:
        return "legacy"
    return "in_host"


def _short_description(task: str, persona: str, limit: int = 60) -> str:
    """The <= 60-char Task description / panel title for one brief (``CoordinatorBriefRow``)."""
    first = " ".join(str(task or "").split())
    label = f"{persona}: {first}" if persona else first
    label = label or (persona or "delegate")
    return label if len(label) <= limit else label[: limit - 1].rstrip() + "…"


def _child_seatbelt(child_deadline: float, tree_deadline: float | None) -> Callable[[], str | None]:
    """The per-call seatbelt clock (``ChildGateEntry.seatbelt``): the same two wall-clock bounds a
    legacy child's kernel loop head checks (``_child_deadline`` / ``_tree_deadline``)."""

    def check() -> str | None:
        now = time.monotonic()
        if now >= child_deadline:
            return "child_timeout"
        if tree_deadline is not None and now >= tree_deadline:
            return "tree_deadline"
        return None

    return check


# DL-2: after a deadline passes with no live stream to close, the watchdog polls this often, for at
# most this long, for a turn that is still connecting (the provider registers its closable stream only
# once the call is under way). Bounded so a watchdog never outlives its turn indefinitely.
_WATCHDOG_POLL_S = 0.25
_WATCHDOG_POLL_WINDOW_S = 30.0


class _DeadlineWatchdog:
    """DL-2 (MD-1): make a child's wall-clock / tree deadline PREEMPT its in-flight model call.

    The kernel reads ``_child_deadline`` / ``_tree_deadline`` only at its loop head
    (``ScigentAgent._delegation_stop``), and a one-shot claude_code turn is one long CLI run, so a
    deadline that passes mid-turn waited out the whole turn. This daemon thread waits until
    ``min(child._child_deadline, child._tree_deadline)`` and then calls
    :func:`scigent.model.inflight.abort_inflight` on the child's session, which interrupts the CLI
    (the provider's inflight closer) and makes the provider raise ``StreamAborted``.

    The deadlines are re-read on every wake so a re-arm (``rearm_delegation_seatbelts``) is honoured.
    After the deadline it aborts only LIVE streams (never arming the session), polling for up to
    :data:`_WATCHDOG_POLL_WINDOW_S`; it exits once an abort lands, when that window lapses, or when
    :meth:`cancel` is called (the child finished). ``fired`` holds the kernel's exit_reason for the
    deadline that fired.
    """

    def __init__(self, child: Any, session_id: str) -> None:
        self._child = child
        self._session_id = session_id
        self._stop = threading.Event()
        self.fired: str | None = None
        self._thread = threading.Thread(target=self._run, name=f"scigent-deadline-{session_id[:12]}", daemon=True)

    def start(self) -> _DeadlineWatchdog:
        self._thread.start()
        return self

    def cancel(self) -> None:
        self._stop.set()

    def _deadline(self) -> tuple[float, str] | None:
        options = []
        child_deadline = getattr(self._child, "_child_deadline", None)
        if child_deadline is not None:
            options.append((float(child_deadline), "wall_clock_timeout"))
        tree_deadline = getattr(self._child, "_tree_deadline", None)
        if tree_deadline is not None:
            options.append((float(tree_deadline), "tree_timeout"))
        return min(options) if options else None

    def _run(self) -> None:
        polled_since: float | None = None
        while not self._stop.is_set():
            target = self._deadline()
            if target is None:
                return
            now = time.monotonic()
            remaining = target[0] - now
            if remaining > 0:
                # Re-read the deadline at least every minute so a re-arm earlier than the old one lands.
                # A re-arm past a deadline that found no live turn resets the verdict.
                self.fired = None
                polled_since = None
                self._stop.wait(min(remaining, 60.0))
                continue
            if self._stop.is_set():
                return
            if self.fired is None:
                logger.info(
                    "delegation: child %s passed its %s; aborting its in-flight turn", self._session_id, target[1]
                )
            self.fired = target[1]
            polled_since = now if polled_since is None else polled_since
            try:
                from scigent.model import inflight

                # NON-arming: an arm would outlive this turn and kill the session's NEXT, legitimate
                # turn (a re-drive, a wind-down). Instead the watchdog itself keeps polling for a
                # moment, which covers a turn still connecting (no closable stream yet); between turns
                # the kernel's loop-head check owns the deadline.
                if inflight.abort_inflight(self._session_id, arm=False):
                    return
            except Exception:  # noqa: BLE001 — a failed abort leaves the cooperative loop-head check
                logger.warning("delegation: deadline abort failed for %s", self._session_id, exc_info=True)
                return
            if now - polled_since >= _WATCHDOG_POLL_WINDOW_S:
                return
            self._stop.wait(_WATCHDOG_POLL_S)


# DL-2: child session id -> its live deadline watchdog; the background rail cancels it when the
# child's worker thread finishes (``_launch_background_child``).
_DEADLINE_WATCHDOGS: dict[str, _DeadlineWatchdog] = {}
_DEADLINE_WATCHDOGS_LOCK = threading.Lock()


def _arm_deadline_watchdog(child: Any) -> _DeadlineWatchdog | None:
    """Arm (replacing any previous) the DL-2 deadline watchdog for ``child``. Never raises."""
    session_id = str(getattr(child, "session_id", "") or "")
    if not session_id:
        return None
    try:
        watchdog = _DeadlineWatchdog(child, session_id)
        with _DEADLINE_WATCHDOGS_LOCK:
            previous = _DEADLINE_WATCHDOGS.pop(session_id, None)
            _DEADLINE_WATCHDOGS[session_id] = watchdog
        if previous is not None:
            previous.cancel()
        return watchdog.start()
    except Exception:  # noqa: BLE001 — the cooperative loop-head check still bounds the child
        logger.warning("delegation: could not arm deadline watchdog for %s", session_id, exc_info=True)
        return None


def _cancel_deadline_watchdog(session_id: str | None) -> None:
    """Cancel and drop the child's DL-2 watchdog, if any. Safe to call twice."""
    if not session_id:
        return
    with _DEADLINE_WATCHDOGS_LOCK:
        watchdog = _DEADLINE_WATCHDOGS.pop(session_id, None)
    if watchdog is not None:
        watchdog.cancel()
        if watchdog.fired is not None:
            # A deadline abort that found no live stream ARMED the session (inflight's arm window);
            # the child is done, so that arm must not kill a resumed turn that starts right after.
            from scigent.model import inflight

            inflight.disarm(session_id)


def _child_dispatch_ctx(
    child_session_id: str, child: Any = None, depth: int = 1, active_dir: Any = None
) -> contextvars.Context:
    """The Context a fan-out child's scigent MCP handler bodies run in (``DispatchContext.ctx``): the
    child's active session and delegation depth >= 1, so ``delegate_*`` refuse exactly as they do for a
    legacy child (whose kernel runs under ``_enter()``).

    It starts as a copy of the delegating HOST thread's Context, so every per-send ContextVar the
    kernel publishes would otherwise still hold the host's values. With ``child`` given, the child's
    own values are published through the kernel's one home for them
    (``ScigentAgent.publish_worker_dispatch_context``: parent context = the child, its tools, its
    cancel event; its activity emitter, trace context, skill-load / delegation sinks), its skill scope
    is bound, and the turn-scoped host bindings (runtime context, kernel tool gate) are cleared — a fan-out child has no kernel turn, so those fail closed.

    The code-dev directory ContextVar is always rebound: to the child's own starting directory
    (``active_dir``), or to ``None`` so a child without one never inherits the delegating host's."""
    from scigent.code_dev.workspace.context import set_active_dir
    from scigent.kernel.session_context import set_active_session_id

    ctx = contextvars.copy_context()

    def prime() -> None:
        set_active_session_id(child_session_id)
        set_active_dir(active_dir)
        # X3: the runtime copy of the ONE counter agrees with the depth stored at creation.
        _depth_var.set(max(1, _current_depth() + 1, int(depth)))
        if child is None:
            return
        publish = getattr(child, "publish_worker_dispatch_context", None)
        if callable(publish):
            publish()
        from scigent.kernel import suspension

        suspension._brief_ctx_var.set(None)
        try:
            from scigent.kernel.agent import _TOOL_GATE_CONTEXT

            _TOOL_GATE_CONTEXT.set(None)
        except ImportError:  # pragma: no cover - the kernel is always importable here
            pass
        scope = getattr(child, "_skill_scope", None)
        if scope is not None:
            from scigent.skills.scope_sink import push_skill_scope

            push_skill_scope(scope)  # this Context is the child's own copy: never popped

    ctx.run(prime)
    return ctx


def _child_run_tool_on_behalf(child: Any, tool_gate: Any, ctx: contextvars.Context) -> Callable[[str, dict], Any]:
    """``DispatchContext.run_tool_on_behalf`` for a fan-out / in-host child's ``request_tool``: the
    kernel's own execute-on-behalf seam (``ScigentAgent._run_tool_on_behalf``: reachable-scope
    resolve, gate, ``_invoke_tool``), gated by THIS child's headless ``ToolGate`` (never ungated: the
    child has no kernel turn, so the gate is bound explicitly), run off the loop in the child's Context."""

    def call(name: str, args: dict[str, Any]) -> str:
        from scigent.kernel.agent import _TOOL_GATE_CONTEXT

        if tool_gate is None:
            raise PermissionError("request_tool: this delegated child has no tool gate")
        token = _TOOL_GATE_CONTEXT.set(tool_gate)
        try:
            out = child._run_tool_on_behalf(name, dict(args or {}))
        finally:
            _TOOL_GATE_CONTEXT.reset(token)
        return out if isinstance(out, str) else json.dumps(out, default=str)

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
    """X3: a fan-out child at ``child_depth`` gets ``delegate_task`` / ``delegate_parallel`` iff it can
    still spawn one more level (``child_depth < max_delegation_depth``). Fan-out children only: their
    nested delegates run on the fan-out substrate (no inline CLI per level); the gate re-checks depth
    and capacity on every call. Returns a copy of ``scope``; the h4 floor still strips them elsewhere."""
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
) -> tuple[Any, Any, Any, frozenset[str]]:
    """``(definition, dispatch, gate_entry, builtin_tools)`` for one minted child.

    The seam to workstreams E (``agent_defs``: the definition and builtin scope;
    ``ScigentAgent.worker_dispatch_kwargs``) and C (``fanout_gate`` / ``dispatch_binding`` /
    ``gates.build_child_tool_gate``). Everything model-facing comes from those homes; nothing is
    authored here."""
    from scigent.bio_tools.dispatch_binding import DispatchContext
    from scigent.delegation import agent_defs
    from scigent.delegation.fanout_gate import ChildGateEntry, DispatchSpec
    from scigent.kernel import gates
    from scigent.permissions.access import session_base_dir

    manifest = scope.get("child_manifest")
    builtin = frozenset(agent_defs.persona_builtin_tools(manifest, config=config))
    kw = child.worker_dispatch_kwargs()
    # Same scigent tool surface the legacy claude_code worker wires: the scoped ToolSpecs, the meta
    # pair only when the capability grants it (``registry_lookup`` present), and the expand wire.
    tool_names = agent_defs.definition_tool_names(
        builtins=builtin,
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
            prompt_inputs=agent_defs.prompt_inputs_from_agent(child),
            model=getattr(child, "_worker_model_override", None),
            max_turns=bounded,
        ),
        config=config,
        tools=tool_names,
        **({"delegation_granted": granted} if granted else {}),  # X3: only a depth-budget child
    )
    if context == "inherit":
        # Plan §3.2.3: an inherit brief runs as the CLI's built-in ``fork`` subagent (it inherits B's
        # conversation = A's history). The fork type carries no persona prompt and ignores model
        # overrides, so the persona's composed prompt (the definition's, from E's seam) leads the
        # dispatched directive; the gate still scopes every call by this child's entry (S1c).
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
    child_dir = scope.get("child_active_dir")
    child_ctx = _child_dispatch_ctx(child_session_id, child, depth=max(1, int(depth)), active_dir=child_dir)
    tool_gate = gates.build_child_tool_gate(child, brief_text=dispatch_prompt, brief_row_id=brief_row_id)
    dispatch_ctx = DispatchContext(
        active_dir=child_dir,
        session_id=child_session_id,
        active_agent_id=str(scope.get("child_agent_id") or ""),
        tool_use_id=None,
        allowed_tools=mcp_names,
        tool_cache_resolver=kw.get("tool_cache_resolver"),
        tool_events=[],
        on_tool_invocation=kw.get("on_tool_invocation"),
        on_tool_result_capture=kw.get("on_tool_result_capture"),
        tool_cache_bypass=kw.get("tool_cache_bypass"),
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
        allowed_builtin_tools=builtin,
        allowed_mcp_tools=mcp_names,
        dispatch=dispatch_ctx,
        allow_fork_subagent=context == "inherit",
        seatbelt=_child_seatbelt(time.monotonic() + float(config.delegate_child_timeout_s), tree_deadline),
        depth=max(1, int(depth)),
        base_dir=lambda: session_base_dir(child_session_id),
    )
    return definition, dispatch, gate_entry, builtin


def _in_host_dispatch(dispatch: Any, *, persona: str, child_agent_id: str, child_session_id: str, config: Any) -> Any:
    """Q-11 (WAVE2 §6.1 steps 1/4): an in-host child runs under the host's PER-PERSONA definition
    (``agent_defs.host_agent_definitions``, static L1–L9), so the dispatch names that definition and
    the dispatched prompt carries this child's L10 block (``render_child_runtime_block``, the one L10
    renderer) ahead of the brief. Nothing model-facing is authored here."""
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


def _mint_fanout_child_and_agent(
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
    persist_brief_row: bool,
) -> tuple[Any, Any]:
    """:func:`_mint_fanout_child` plus the constructed agent (the Q-11 legacy fallback re-uses it)."""
    from scigent.delegation.child_streams import child_spawn_hook_registered, notify_child_spawned
    from scigent.delegation.fanout import FanoutChildSpec
    from scigent.delegation.fanout_bridge import FANOUT_BACKEND, STATE_MINTED

    parent_session_id = str(parent_ctx["parent_session_id"])
    child_tools = scope["child_tools"]
    child_agent_id = scope["child_agent_id"]
    bounded = max(_CHILD_ITERATION_FLOOR, min(int(max_iterations), int(config.max_delegate_iterations)))
    # The child's fixed directory reaches it as one line composed after the advisory.
    advisory = "\n\n".join(
        part for part in (scope.get("child_advisory"), _child_dir_brief_line(scope, str(child_agent_id))) if part
    )
    child_brief = _child_brief_prefix(parent_session_id, advisory or None)
    runtime_db = _state_db()
    child = _construct_child_agent(
        config=config,
        parent_session_id=parent_session_id,
        child_agent_id=child_agent_id,
        child_manifest=scope["child_manifest"],
        child_tools=child_tools,
        child_brief=child_brief,
        runtime_db=runtime_db,
    )
    child_session_id = str(child.session_id)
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
            worker_model_override=getattr(child, "_worker_model_override", None),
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
        _bind_child_reach(runtime_db, child_session_id, scope.get("child_active_dir"), scope.get("child_contract"))
    except Exception as exc:  # noqa: BLE001 — a child B cannot address durably is never dispatched
        logger.warning("fan-out child %s runtime persistence failed", child_session_id, exc_info=True)
        raise refuse("fanout_runtime_persistence_error") from exc
    brief_row_id: int | None = None
    if persist_brief_row:
        try:
            ids = runtime_db.append_messages(
                child_session_id, [{"role": "user", "turn_id": 1, "content": dispatch_prompt}]
            )
            brief_row_id = ids[-1] if ids else None
        except Exception:  # noqa: BLE001 — the transcript row is presentation; the brief rides the dispatch
            logger.warning("fan-out child %s brief row write failed", child_session_id, exc_info=True)
    if child_spawn_hook_registered():
        notify_child_spawned(child_session_id, parent_session_id, child_agent_id)
    try:
        definition, dispatch, gate_entry, builtin = _fanout_child_parts(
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
        if mode == "in_host":
            dispatch = _in_host_dispatch(
                dispatch,
                persona=str(brief.get("persona", "")),
                child_agent_id=str(child_agent_id),
                child_session_id=child_session_id,
                config=config,
            )
    except Exception as exc:  # noqa: BLE001 — fail closed: an uncompilable child never reaches B
        logger.exception("fan-out child %s could not be compiled", child_session_id)
        raise refuse("fanout_dispatch_failed", detail=repr(exc)[:200]) from exc
    profile = getattr(child, "profile", None)
    spec = FanoutChildSpec(
        child_session_id=child_session_id,
        brief_id=brief_id,
        background_task_id=background_task_id,
        persona=str(brief.get("persona", "")),
        context=context,
        definition=definition,
        dispatch=dispatch,
        gate_entry=gate_entry,
        builtin_tools=builtin,
        brief_row_id=brief_row_id,
        turn_id=1,
        user_id_int=int(getattr(profile, "user_id_int", None) or 1),
        deadline_monotonic=time.monotonic() + float(config.delegate_child_timeout_s),
        tool_specs=tuple(t for t in child_tools if t.name in set(_child_mcp_tool_names(scope))),
        parent_session_id=parent_session_id,
    )
    return spec, child


def _mint_fanout_child(
    *,
    brief: Mapping[str, Any],
    scope: Mapping[str, Any],
    parent_ctx: dict[str, Any],
    config: Any,
    context: Literal["fresh", "inherit"],
    run_in_background: bool,
    fanout_id: str = "",
    mode: str = "fresh",
    max_iterations: int = 64,
    tree_deadline: float | None = None,
    persist_brief_row: bool = True,
) -> Any:
    """Pre-mint ONE fan-out / in-host child and return its ``fanout.FanoutChildSpec``.

    In order: the ``sessions`` row (through ``_construct_child_agent``, the sole construction site, so
    the row equals a legacy child's), ``delegate_runtime`` (the legacy keys plus ``fanout_id``,
    ``brief_id``, ``fanout_state='minted'``, ``backend='cc_subagent'``, ``mode``, ``context``; the
    panel derives "launching" from it), the dispatched brief as the child's first user row (its
    ``brief_row_id`` is what the child page acks), the spawn push, then the definition / dispatch /
    gate entry (:func:`_fanout_child_parts`).

    ``fanout_id`` / ``mode`` / ``max_iterations`` / ``tree_deadline`` / ``persist_brief_row`` are
    additive to the pinned signature. Raises :class:`_FanoutMintRefused` (no compute started; a
    created row is stamped terminal) for a failed runtime write or a child that cannot be compiled.
    """
    spec, _child = _mint_fanout_child_and_agent(
        brief=brief,
        scope=scope,
        parent_ctx=parent_ctx,
        config=config,
        context=context,
        run_in_background=run_in_background,
        fanout_id=fanout_id,
        mode=mode,
        max_iterations=max_iterations,
        tree_deadline=tree_deadline,
        persist_brief_row=persist_brief_row,
    )
    return spec


def _host_fork_inputs(parent_session_id: str) -> tuple[str | None, str | None, str]:
    """``(host_sdk_session_id, host_tool_use_id P_A, cwd)`` for a ``FanoutRequest``.

    ``cwd`` is A's worker cwd (the host's session artifact dir, ``ScigentAgent._call_llm``'s
    ``extra["cwd"]``), which a forked resume requires equal. P_A comes from the in-flight MCP call
    (workstream C's ``current_tool_use_id``). Either id may be None; B then picks its non-fork path."""
    sdk_sid: str | None = None
    tool_use_id: str | None = None
    cwd = "."
    try:
        row = _state_db().get_session(parent_session_id) or {}
        sdk_sid = row.get("worker_sdk_session_id") or None
    except Exception:  # noqa: BLE001 — fork inputs are best-effort
        logger.debug("host sdk session lookup failed for %s", parent_session_id, exc_info=True)
    try:
        from scigent.bio_tools.dispatch_binding import current_tool_use_id

        tool_use_id = current_tool_use_id()
    except Exception:  # noqa: BLE001
        tool_use_id = None
    try:
        from scigent.artifacts import resolve_artifact_dir

        cwd = str(resolve_artifact_dir(session_id=parent_session_id))
    except Exception:  # noqa: BLE001
        logger.debug("host cwd resolution failed for %s", parent_session_id, exc_info=True)
    return sdk_sid, tool_use_id, cwd


def _fail_minted_children(specs: list[tuple[int, Any]], error: str) -> list[dict[str, Any]]:
    """B never accepted these children: stamp each pre-minted row terminal through the SAME CAS the
    bridge uses (a racing finalizer simply loses), and report each as a synchronous refusal. No
    ``ChildFinishedEvent`` — the host hears about them in this tool result instead."""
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
            logger.warning("could not stamp unlaunched fan-out child %s", spec.child_session_id, exc_info=True)
        release_child_stream(spec.child_session_id)
        refusals.append({"brief_index": idx, "ok": False, "error": error, "child_session_id": spec.child_session_id})
    return refusals


def _submit_fanout(
    *,
    routed: list[tuple[int, Mapping[str, Any], Mapping[str, Any], BriefRoute]],
    parent_ctx: dict[str, Any],
    config: Any,
    max_iterations: int,
    tree_deadline: float | None,
    nested: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Mint every B-routed brief and hand them to the supervisor as ONE ``FanoutRequest``.

    Returns ``(tasks, refusals, warnings)``. Task entries carry ``child_session_id`` and
    ``status="launching"`` (the B child's derived panel state, plan §3.3).

    ``nested`` (X3): the delegator is itself a delegated child. Its children run fresh (a fork of the
    HOST transcript is not theirs to inherit) and are placed by ``FanoutSupervisor.submit_nested``
    (the delegator's own B when it can adopt them, else a new B)."""
    from scigent.delegation.fanout import FanoutRequest, get_fanout_supervisor, select_fanout_mode
    from scigent.delegation.fanout_sink import SessionUpdatesFanoutSink

    parent_session_id = str(parent_ctx["parent_session_id"])
    if nested:
        mode, mode_warnings = "fresh", ()
    else:
        mode, mode_warnings = select_fanout_mode(config.fanout_mode, [route.context for *_, route in routed])
    parent_depth = _delegation_depth(parent_ctx)
    fanout_id = f"fo_{uuid.uuid4().hex[:16]}"
    refusals: list[dict[str, Any]] = []
    minted: list[tuple[int, Any]] = []
    for idx, brief, scope, route in routed:
        scope = _with_delegation_grant(scope, config=config, child_depth=parent_depth + 1)
        try:
            spec = _mint_fanout_child(
                brief=brief,
                scope=scope,
                parent_ctx=parent_ctx,
                config=config,
                # Fresh mode downgrades inherit (select_fanout_mode returned the warning).
                context=route.context if mode == "fork" else "fresh",
                # S3b: fresh → background; fork → foreground (one coordinator wake).
                run_in_background=mode != "fork",
                fanout_id=fanout_id,
                mode=mode,
                max_iterations=_coerce_iterations(brief.get("max_iterations"), max_iterations),
                tree_deadline=tree_deadline,
            )
        except _FanoutMintRefused as refused:
            refusals.append({"brief_index": idx, **refused.payload})
            continue
        minted.append((idx, spec))
    if not minted:
        return [], refusals, list(mode_warnings)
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
        parent_depth=parent_depth,
    )
    try:
        supervisor = get_fanout_supervisor()
        handle = supervisor.submit_nested(request) if nested else supervisor.submit(request)
    except Exception:  # noqa: BLE001 — B never took them: refuse synchronously, rows stamped terminal
        logger.exception("fan-out %s submit failed", fanout_id)
        return [], refusals + _fail_minted_children(minted, "fanout_dispatch_failed"), list(mode_warnings)
    by_child = {str(t.get("child_session_id")): t for t in handle.tasks if isinstance(t, Mapping)}
    tasks: list[dict[str, Any]] = []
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
    return tasks, refusals, [*mode_warnings, *handle.warnings]


# -- Q-11: a single background delegate_task as a background subagent of the host's own process ----


def _launch_in_host_child(
    *,
    task_brief: str,
    persona: str,
    tool_allowlist: str,
    max_iterations: int,
    scope: Mapping[str, Any],
    parent_ctx: dict[str, Any],
    config: Any,
) -> dict[str, Any]:
    """Q-11 step 3: pre-mint the child, register it on the host's ``InHostDelegates`` and return
    today's background handle plus ``dispatch_directive`` (folded into the tool result).

    ``spec.legacy_fallback`` (Q-11 step 7) runs this SAME row on the legacy rail
    (``_launch_background_child`` → ``_run_one_brief(prebuilt_child=…)``), clearing ``fanout_state``
    first. B calls it only after ``InHostDelegates.claim_legacy_fallback`` won; it is one-shot. If the
    host registration itself fails, it runs at once (exactly one owner either way)."""
    from scigent.delegation.fanout import get_fanout_supervisor
    from scigent.delegation.fanout_prompts import render_host_single_directive

    if (refused := _depth.usage_refusal()) is not None:
        return refused
    host_session_id = str(parent_ctx["parent_session_id"])
    try:
        spec, child = _mint_fanout_child_and_agent(
            brief={"task": task_brief, "persona": persona},
            scope=scope,
            parent_ctx=parent_ctx,
            config=config,
            context="fresh",
            run_in_background=True,
            fanout_id=f"host:{host_session_id}",
            mode="in_host",
            max_iterations=max_iterations,
            tree_deadline=None,
            # The legacy fallback runs this row through `_run_one_brief(prebuilt_child=…)`, whose kernel
            # appends the brief itself; a pre-written row would show it twice.
            persist_brief_row=False,
        )
    except _FanoutMintRefused as refused:
        return refused.payload
    launch_ctx = contextvars.copy_context()
    fired = threading.Lock()

    def legacy_fallback() -> dict[str, Any] | None:
        if not fired.acquire(blocking=False):
            return None  # one-shot
        try:
            _state_db().merge_delegate_runtime(
                spec.child_session_id, {"fanout_state": None, "backend": None, "fallback": "legacy"}
            )
        except Exception:  # noqa: BLE001 — presentation only; the child still runs
            logger.warning("could not clear fanout_state for %s", spec.child_session_id, exc_info=True)
        return launch_ctx.run(
            functools.partial(
                _launch_background_child,
                task_id=spec.background_task_id,
                task_brief=task_brief,
                persona=persona,
                tool_allowlist=tool_allowlist,
                max_iterations=max_iterations,
                config=config,
                parent_ctx=parent_ctx,
                tree_deadline=None,
                rollup_cost_to_parent=True,
                prebuilt_child=child,
            )
        )

    spec.legacy_fallback = legacy_fallback
    try:
        delegates = get_fanout_supervisor().in_host(host_session_id, create=True)
        if delegates is None:
            raise RuntimeError("no in-host delegates for a live host")
        delegates.mint(spec)
        directive = render_host_single_directive(brief_id=spec.brief_id, subagent_type=spec.dispatch.subagent_type)
    except Exception:  # noqa: BLE001 — not registered in-host: run the SAME row on the legacy rail now
        logger.exception("in-host registration failed for %s; running it on the legacy rail", spec.child_session_id)
        result = legacy_fallback() or {"ok": False, "error": "fanout_dispatch_failed"}
        if result.get("ok") is False:
            # The legacy rail refused too (e.g. background_capacity_full): nothing runs this pre-minted
            # row, and the model reads the refusal synchronously — stamp it terminal (no event).
            _fail_minted_children([(0, spec)], "fanout_dispatch_failed")
        return result
    return {
        "ok": True,
        "background": True,
        "background_task_id": spec.background_task_id,
        "status": "running",
        "child_session_id": spec.child_session_id,
        "dispatch_directive": directive,
    }


# -- X3: nested (depth > 0) delegation -------------------------------------------------------------

#: How often a nested delegator polls its children's durable status, and the grace past their deadline.
_NESTED_POLL_S = 0.5
_NESTED_GRACE_S = 60.0


def _nested_done(status: Any) -> bool:
    from scigent.runtime.park import PARK_STATUSES
    from scigent.state.db import SESSION_TERMINAL_STATUSES

    return status in SESSION_TERMINAL_STATUSES or status in PARK_STATUSES or status == _INTERRUPTED_STATUS


def _stop_nested_children(child_ids: list[str], reason: str) -> None:
    """Cascade: stop the nested children a delegator is no longer waiting for (each B cascades on)."""
    for csid in child_ids:
        sup = _fanout_supervisor_owning(csid)
        if sup is None:
            continue
        try:
            sup.stop_child(csid, reason)
        except Exception:  # noqa: BLE001 - one failed stop must not strand the rest
            logger.warning("nested delegation: stop of %s failed", csid, exc_info=True)


def _await_nested_children(
    child_ids: list[str], *, deadline: float, cancel_event: Any = None, delegator_session_id: str | None = None
) -> str | None:
    """Block until every child is terminal / parked / interrupted. Returns None, or the reason the
    wait ended early: ``"stopped"`` when the delegator was cancelled or is itself no longer running
    (stopped, parked, timed out: its children are then cascaded), ``"child_timeout"``.

    The wait is a declared blocking section (:func:`_nested_blocking`): on a shared executor thread it
    lends the pool one extra worker, so the children it waits for can still run their tool bodies and
    finalize on that pool however many delegators wait at once."""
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


def _run_nested_delegation(
    *,
    briefs: list[Any],
    parent_ctx: dict[str, Any],
    config: Any,
    max_iterations: int,
) -> list[dict[str, Any]]:
    """X3: a delegated child's own delegation, one result per brief (in order). SYNCHRONOUS on purpose:
    below the host a backgrounded grandchild would be an orphan, so the delegator waits, and cascade
    stop / bottom-up park stay plain tree walks.

    Fan-out-routed briefs run as fan-out children (``_submit_fanout(nested=True)``: the delegator's
    own B when it can adopt them, else a new B), so no inline CLI is stacked per level. Briefs the
    router keeps on the legacy rail (R2/R3) run inline one at a time afterwards (depth-first)."""
    results: dict[int, dict[str, Any]] = {}
    routed: list[tuple[int, dict[str, Any], dict[str, Any], BriefRoute]] = []
    legacy: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    for idx, brief in enumerate(briefs):
        if not isinstance(brief, dict):
            results[idx] = {
                "ok": False,
                "error": "malformed_brief",
                "hint": "each brief must be an object with a `task` string.",
            }
            continue
        scope = _brief_scope(brief, parent_ctx=parent_ctx, config=config)
        if "error" in scope:
            results[idx] = dict(scope["error"])
            continue
        route = route_brief(
            brief, scope=scope, config=config, persona_manifest=scope.get("child_manifest"), brief_index=idx
        )
        if (refused := _code_dev_route_refusal(scope, route)) is not None:
            results[idx] = refused  # Q4: a code-dev child never runs inline on the legacy rail
        elif route.route == "fanout":
            routed.append((idx, brief, scope, route))
        else:
            legacy.append((idx, brief, scope))
    child_by_idx: dict[int, str] = {}
    if routed:
        if (refused := _depth.capacity_refusal()) is not None:
            for idx, *_ in routed:
                results[idx] = dict(refused)
        else:
            tasks, refusals, _warnings = _submit_fanout(
                routed=routed,
                parent_ctx=parent_ctx,
                config=config,
                max_iterations=max_iterations,
                tree_deadline=None,
                nested=True,
            )
            for r in refusals:
                results[int(r.get("brief_index", -1))] = {k: v for k, v in r.items() if k != "brief_index"}
            child_by_idx = {int(t["brief_index"]): str(t["child_session_id"]) for t in tasks}
    for idx, brief, scope in legacy:
        with _nested_blocking():  # a whole inline child run: lend the shared pool a worker meanwhile
            results[idx] = _run_one_brief(
                task_brief=str(brief.get("task", "")),
                persona=str(brief.get("persona", "")),
                tool_allowlist=str(brief.get("tool_allowlist", "")),
                max_iterations=_coerce_iterations(brief.get("max_iterations"), max_iterations),
                config=config,
                parent_ctx=parent_ctx,
                rollup_cost_to_parent=True,
                **_child_bind_kwargs(scope),
            )
    if child_by_idx:
        ids = list(child_by_idx.values())
        deadline = time.monotonic() + float(config.delegate_child_timeout_s) + _NESTED_GRACE_S
        early = _await_nested_children(
            ids,
            deadline=deadline,
            cancel_event=parent_ctx.get("cancel_event"),
            delegator_session_id=str(parent_ctx.get("parent_session_id") or "") or None,
        )
        if early is not None:
            _stop_nested_children(ids, "fanout_stopped" if early == "stopped" else "child_timeout")
        for idx, csid in child_by_idx.items():
            results[idx] = get_delegation_result(csid)
    return [results.get(k, {"ok": False, "error": "malformed_brief"}) for k in range(len(briefs))]


def _delegate_code_dev_child(
    *,
    brief: dict[str, Any],
    background: bool,
    parent_ctx: dict[str, Any],
    config: Any,
    max_iterations: int,
) -> dict[str, Any]:
    """Q4: ``delegate_task`` from a code session. The child runs on the fan-out substrate only, as a
    B fan-out of width 1: in the background at the host (the usual handle comes back at once), else
    synchronously (:func:`_run_nested_delegation`, which never falls back to the legacy rail for it)."""
    if not background:
        return _run_nested_delegation(
            briefs=[brief], parent_ctx=parent_ctx, config=config, max_iterations=max_iterations
        )[0]
    scope = _brief_scope(brief, parent_ctx=parent_ctx, config=config)
    if "error" in scope:
        return dict(scope["error"])
    route = route_brief(brief, scope=scope, config=config, persona_manifest=scope.get("child_manifest"), brief_index=0)
    if (refused := _code_dev_route_refusal(scope, route)) is not None:
        return refused
    tasks, refusals, warnings = _submit_fanout(
        routed=[(0, brief, scope, route)],
        parent_ctx=parent_ctx,
        config=config,
        max_iterations=max_iterations,
        tree_deadline=None,
    )
    if refusals or not tasks:
        first = refusals[0] if refusals else {"ok": False, "error": "fanout_dispatch_failed"}
        return {k: v for k, v in first.items() if k != "brief_index"}
    task = tasks[0]
    out: dict[str, Any] = {
        "ok": True,
        "background": True,
        "background_task_id": task.get("background_task_id"),
        "child_session_id": task.get("child_session_id"),
        "status": task.get("status") or "running",
    }
    if warnings:
        out["warnings"] = list(warnings)
    return out


def _is_fanout_row(row: Mapping[str, Any] | None) -> bool:
    """A child whose ``delegate_runtime.backend`` is the fan-out backend (B or in-host). Wave-1 rows
    never carry it, so every check built on this is a no-op for them."""
    if not row:
        return False
    raw = row.get("delegate_runtime")
    if isinstance(raw, str):
        if "cc_subagent" not in raw:
            return False
        try:
            raw = json.loads(raw)
        except ValueError:
            return False
    return isinstance(raw, Mapping) and raw.get("backend") == "cc_subagent"


def _fanout_supervisor_owning(child_session_id: str) -> Any | None:
    """The live supervisor iff it owns this child (a live B or in-host child); never creates one."""
    from scigent.delegation.fanout import current_fanout_supervisor

    supervisor = current_fanout_supervisor()
    if supervisor is None:
        return None
    try:
        return supervisor if supervisor.owns_child(child_session_id) else None
    except Exception:  # noqa: BLE001 — an unanswerable ownership probe falls through to the legacy stop
        logger.warning("fan-out ownership probe failed for %s", child_session_id, exc_info=True)
        return None


@bio_tool()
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
    from scigent.config import ScigentConfig

    config = ScigentConfig.from_env()
    # X3: the recursion floor is the ONE depth counter (bounded by max_delegation_depth), not
    # "host only". Below the host a fan-out is synchronous (no orphaned background grandchildren)
    # and needs the fan-out substrate (no inline CLI per child).
    if (refused := _depth.depth_refusal(_current_depth(), config)) is not None:
        return refused
    if _current_depth() > 0 and config.fanout_mode == "legacy":
        return {
            "ok": False,
            "error": "no_nested_fanout",
            "hint": "delegate_parallel is host-only; a delegated child cannot fan out.",
        }
    parent_ctx = _resolve_parent_context()
    if not parent_ctx:
        return {
            "ok": False,
            "error": "no_parent_context",
            "hint": "delegate_parallel must be invoked from inside a ScigentAgent conversation.",
        }
    if (refused := _autonomy_refusal(parent_ctx)) is not None:
        return refused  # Q5 first, with its own wording (the gate below re-applies it as part of its rule)
    # Q5 + X3: one rule (mode 0 has no children; the depth cap on the ONE counter).
    depth, refused = _spawn_gate(parent_ctx, config)
    if refused is not None:
        return refused
    if depth > 0:
        if config.fanout_mode == "legacy":
            return {
                "ok": False,
                "error": "no_nested_fanout",
                "hint": "delegate_parallel is host-only; a delegated child cannot fan out.",
            }
        results = _run_nested_delegation(
            briefs=list(briefs or []), parent_ctx=parent_ctx, config=config, max_iterations=max_iterations
        )
        done = [{"brief_index": k, **r} for k, r in enumerate(results) if r.get("ok") is not False]
        refused_rows = [{"brief_index": k, **r} for k, r in enumerate(results) if r.get("ok") is False]
        return {
            "ok": True,
            "background": False,
            "n_launched": len(done),
            "results": done,
            "n_refused": len(refused_rows),
            "refusals": refused_rows,
        }
    if not briefs:
        # SOFT-2871: the zero-count case in the HANDLES envelope. It has to be the same shape as a real
        # fan-out — a caller (or the outcome-capture builder) that has to branch on emptiness to know
        # which contract it is reading is a second contract.
        return {"ok": True, "background": True, "n_launched": 0, "tasks": [], "n_refused": 0, "refusals": []}

    # h6 (SOFT-1514/SOFT-2103): ONE cooperative wall-clock deadline SHARED by this batch's children, so
    # all siblings are bounded together and not just each independently. 0 disables.
    #
    # SOFT-2871: `tree_deadline` used to serve two masters — this shared child-side ceiling AND a clamp on
    # each per-future join wait. The join is gone, so only the first meaning survives; it is handed to
    # every child via `_launch_background_child` and enforced inside the child's own kernel loop. Note
    # this also retires the reason `delegate_child_timeout_s` was read here: the per-child reap now lives
    # on the background rail (`delegate_child_timeout_s + _BG_JOIN_GRACE_S`), identical to delegate_task's.
    tree_deadline = time.monotonic() + config.max_delegation_tree_s if config.max_delegation_tree_s > 0 else None

    tasks: list[dict[str, Any]] = []
    refusals: list[dict[str, Any]] = []
    # Wave 2 (plan §3.2.0): with SCIGENT_FANOUT_MODE != legacy each brief is routed (R0–R4); B-routed
    # briefs are collected here and minted/submitted as ONE fan-out after the legacy launches. With
    # the flag off (R0 for every brief) nothing below the `continue` changes.
    fanout_on = config.fanout_mode != "legacy"
    routed: list[tuple[int, dict[str, Any], dict[str, Any], BriefRoute]] = []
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
        persona = str(brief.get("persona", ""))
        tool_allowlist = str(brief.get("tool_allowlist", ""))
        # Validate SYNCHRONOUSLY, per brief, exactly as delegate_task's background arm does: a bad
        # persona / allowlist (or an active_dir / contract out of bounds) is a caller error and must come
        # back NOW, in `refusals`, rather than as a deferred done-notice the host has to wait a turn for.
        scope = _brief_scope(brief, parent_ctx=parent_ctx, config=config)
        if "error" in scope:
            refusals.append({"brief_index": idx, **scope["error"]})
            continue
        if fanout_on or scope["code_dev_child"]:
            route = route_brief(
                brief,
                scope=scope,
                config=config,
                persona_manifest=scope.get("child_manifest"),
                brief_index=idx,
            )
            if (refused := _code_dev_route_refusal(scope, route)) is not None:
                refusals.append({"brief_index": idx, **refused})  # Q4: never the legacy rail
                continue
            if route.route == "fanout":
                routed.append((idx, brief, scope, route))
                continue
        # THE hard requirement of SOFT-2871: a FRESH uuid per sibling, never one batch id reused. The
        # gateway's pending-children drain dedups by field equality, so two siblings failing identically
        # under a shared id would collapse into a single narration and one completion would vanish —
        # which is the very class of loss this change exists to end.
        task_id = uuid.uuid4().hex[:12]
        handle = _launch_background_child(
            task_id=task_id,
            task_brief=str(brief.get("task", "")),
            persona=persona,
            tool_allowlist=tool_allowlist,
            # SOFT-2871: coerce defensively. This used to run INSIDE the fan-out worker, where a
            # non-numeric override raised into the future and came back as that child's `child_raised`;
            # on the host thread an uncaught raise would take down the whole tool call, turning one
            # malformed brief into a total failure. `_run_one_brief` clamps to [8, ceiling] anyway.
            max_iterations=_coerce_iterations(brief.get("max_iterations"), max_iterations),
            config=config,
            parent_ctx=parent_ctx,
            tree_deadline=tree_deadline,
            # SOFT-2871: keep the host governor's view of fan-out spend that the join used to provide,
            # now written one row per child as each lands. See `_log_child_cost_rollup`.
            rollup_cost_to_parent=True,
            **_child_bind_kwargs(scope),
        )
        if not handle.get("ok"):
            refusals.append({"brief_index": idx, **handle})
            continue
        tasks.append({"brief_index": idx, "background_task_id": task_id, "status": "running"})

    if routed:
        # The B part of a (possibly mixed) fan-out: same tree_deadline, ONE combined
        # handle list in brief order (plan §3.2.0 "a mixed call is split").
        fanout_tasks, fanout_refusals, warnings = _submit_fanout(
            routed=routed,
            parent_ctx=parent_ctx,
            config=config,
            max_iterations=max_iterations,
            tree_deadline=tree_deadline,
        )
        tasks = sorted([*tasks, *fanout_tasks], key=lambda t: int(t["brief_index"]))
        refusals = sorted([*refusals, *fanout_refusals], key=lambda r: int(r.get("brief_index", -1)))
        envelope: dict[str, Any] = {
            "ok": True,
            "background": True,
            "n_launched": len(tasks),
            "tasks": tasks,
            "n_refused": len(refusals),
            "refusals": refusals,
        }
        if warnings:
            envelope["warnings"] = list(warnings)
        return envelope

    return {
        "ok": True,
        "background": True,
        "n_launched": len(tasks),
        "tasks": tasks,
        "n_refused": len(refusals),
        "refusals": refusals,
    }


# h4: @bio_tool derives {"type": "array"} from the bare `list` annotation but CANNOT infer the per-item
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
