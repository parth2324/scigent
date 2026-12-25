"""Stop a SPECIFIC delegated child, by session id (SOFT-3071 #3).

SOFT-2844 (D1) already fixed the cancel plumbing this needed: a background child
owns a FRESH ``threading.Event`` rather than aliasing the parent's turn-scoped
one, and ``_BackgroundChildPool`` registers it so an explicit tree-cancel
(``cancel_background_children`` / ``ScigentAgent.interrupt(cancel_children=True)``)
can reach it. What that gives you is "cancel EVERY child of this host", keyed by
the PARENT session id.

What it does not give you is "stop THAT child" — which is what a user asking to
stop one delegation means, and what the host had no verb for at all. This module
adds exactly that and nothing else: **the same Event, indexed by a second key.**
It mints no Event of its own and owns no lifecycle; ``spawn`` hands it the
child's existing cancel Event at the moment the child's session id first exists.
A second Event here would be a second source of truth for one child's
cancellation, which is the bug class SOFT-2844 D1 just finished removing.

It also tracks something the pool deliberately does not: whether a stop was
REQUESTED, separately from whether it has taken effect. The stop is cooperative —
honored at the child's next kernel-loop head (``_delegation_stop`` reads the
Event), and Python cannot kill a thread mid-tool-call or cut an in-flight worker
subprocess (SOFT-1368) — so between the request and the child noticing there is a
real interval in which the honest answer is "stopping", not "stopped". Callers
MUST NOT collapse the two; see :func:`stop_state`.

SOFT-3118 adds a THIRD interval between them. A stop no longer only signals: it
cancels the child's background runs, aborts its in-flight model IO, and then —
once the child's own run has returned — drives ONE bounded, local-tools-only turn
so the child hands back what it had instead of stranding it. That turn runs on a
different thread from the child's run, after ``unregister``, so ``_LIVE`` alone
cannot see it; :func:`winding_down` can, and :func:`stop_state` reports
``winding_down``. It is one-shot by construction (:func:`begin_winddown` is a
test-and-set latch), because a teardown that can re-enter itself is worse than no
teardown at all.

SOFT-3152 adds one more index, for the same reason the session-id one exists: an
Event is not enough to stop a child. The kernel's mid-tool-batch abort check reads
``ScigentAgent._interrupt_requested``, a flag only ``ScigentAgent.interrupt()`` ever set —
on the object it was called on — so a signalled child sat through its ENTIRE
remaining tool batch (K x ``tool_dispatch_timeout_s``) before reaching the loop head
that reads the Event. :func:`bind_agent` therefore indexes the child's agent OBJECT
by its own Event, and every Event-setting path goes through :func:`signal_stop`,
which sets both. The reference is WEAK: this module indexes lives it does not own,
and a registry that could keep a finished child agent resident would be a leak with
the shape of a feature.

Lifetime is RAM-only and single-process, matching the thing it indexes (a live
thread). A gateway restart loses stop requests, but it also loses the children,
and process-death reconciliation stamps orphaned delegate rows ``interrupted``
independently.
"""

from __future__ import annotations

import logging
import threading
import weakref
from typing import Any, Literal

logger = logging.getLogger(__name__)

# child_session_id -> that child's own stop Event. Guarded by _LOCK for both
# mutation and iteration; entries are added at spawn and removed when the child's
# run returns (including on crash), so a leak here would mean a child thread
# leaked too.
_LIVE: dict[str, threading.Event] = {}
# Children whose stop was requested. Kept SEPARATE from _LIVE so the request
# survives the child's deregistration — otherwise "did my stop take effect?"
# becomes unanswerable the moment the child exits, which is precisely when the
# host asks.
_REQUESTED: set[str] = set()
# SOFT-3118. Children whose WIND-DOWN turn is running RIGHT NOW (the bounded "report what you have"
# turn `stop_delegation` drives after the cooperative cancel lands). Kept apart from `_LIVE` because
# the wind-down runs on a DIFFERENT thread from the child's own run, after that run has already
# deregistered: at that instant `_LIVE` says nothing is running and the honest answer is still not
# "stopped", because a turn is executing.
_WINDDOWN_ACTIVE: set[str] = set()
# Children whose wind-down was EVER started. A latch, never cleared by `finish_winddown` — it is what
# makes the wind-down one-shot. Without it a second (or third) `stop_delegation` arriving after the
# first wind-down finished would re-drive a child that has already reported and been stamped, which
# is the loop SOFT-3118 forbids.
_WINDDOWN_STARTED: set[str] = set()
# SOFT-3152. The live child AGENT for each child session, so a stop can latch the flag the kernel's
# mid-tool-batch abort actually reads (`_interrupt_requested`) and not only the Event its loop head
# reads. Keyed by SESSION ID, not by Event: an Event is not unique to a child. A resumed child is
# registered with `parent_ctx["cancel_event"]` — the host TURN's shared Event — so two concurrent
# resumes would collide on one key, leaving a stop on child A latching child B's flag, and the first
# `unregister` would evict the other's still-live binding. Session ids collide with nothing. WEAK
# values — see the module docstring; an entry whose agent has been collected simply disappears.
_AGENTS: weakref.WeakValueDictionary[str, Any] = weakref.WeakValueDictionary()
# SOFT-3576. Authored scripts outlive the delegated child thread that launched
# them, so they cannot share `_LIVE`'s one-event-per-child lifecycle. One event
# is indexed by both owner session and opaque resource id; mutation is locked,
# while every `.set()` happens after the lock is released.
_RESOURCES_BY_OWNER: dict[str, dict[str, threading.Event]] = {}
_RESOURCES_BY_ID: dict[str, tuple[str, threading.Event]] = {}
_LOCK = threading.Lock()

StopState = Literal["running", "stopping", "winding_down", "stopped", "unknown"]


def register(child_session_id: str, stop_event: threading.Event) -> None:
    """Index a live child's EXISTING cancel Event (SOFT-2844 D1's) by its session id.

    Called once, as soon as the child's session id exists. Never mint an Event to
    pass here — one child must have exactly one cancellation source of truth.
    """
    if not child_session_id:
        return
    with _LOCK:
        _LIVE[child_session_id] = stop_event


def bind_agent(child_session_id: str, agent: Any) -> None:
    """Index a REGISTERED child's agent object by its cancel Event (SOFT-3152).

    A no-op for a child this module has never seen, which is the guard that keeps the index
    meaningful: only a background/resumed child owns its Event, while an INLINE child reads the host
    TURN's Event, and binding several inline siblings to one shared Event would silently keep only
    the last of them. Call it after :func:`register`, at the point the child's session id and its
    agent object both exist.

    The reference is weak, so this never keeps a finished child alive; :func:`unregister` drops the
    entry eagerly anyway so the index tracks the same window ``_LIVE`` does.
    """
    if not child_session_id or agent is None:
        return
    with _LOCK:
        if child_session_id not in _LIVE:
            return
        try:
            _AGENTS[child_session_id] = agent
        except TypeError:  # a non-weakref-able double (tests) simply goes unindexed
            logger.debug("stop registry: %s is not weak-referenceable; no agent bound", type(agent).__name__)


def signal_stop(stop_event: threading.Event) -> bool:
    """Deliver a stop to ONE child: set its Event AND latch its agent's ``_interrupt_requested``.

    The door every stop path that can reach a child's OWN Event goes through (SOFT-3152), because
    setting the Event alone is only half a stop. Scoped deliberately: an INLINE child reads the host
    TURN's Event, which ``ScigentAgent.interrupt`` sets directly, so it still gets the Event without the
    flag — ``bind_agent`` refuses to index inline children precisely because several siblings share
    one Event and only the last would survive. Closing that residual needs generation-keyed
    registries (SOFT-3141), not a wider claim here. The Event is read at the child's kernel LOOP HEAD; a child mid tool-batch does not
    reach that head until the batch drains, and the check that lets it leave the batch early
    (``_dispatch_tools_concurrent``'s per-result ``_interrupt_requested`` break) reads a FLAG that
    only ``ScigentAgent.interrupt()`` ever wrote — on the object it was called on, which for a delegated
    child is nobody. So a signalled child sat through its whole remaining batch at
    ``tool_dispatch_timeout_s`` per tool. Setting both closes that window.

    Returns whether an agent was reachable to latch. Deliberately NOT a failure when it is False: a
    child whose agent has not been built yet (a launch still queued) or has already been collected is
    still correctly stopped by the Event.
    """
    with _LOCK:
        # EVERY child registered against this Event, not one. A shared Event (the resume path binds
        # the host turn's) legitimately covers several children, and "stop what this Event stands
        # for" means all of them — latching only one would silently leave siblings running out their
        # tool batches.
        sids = [sid for sid, ev in _LIVE.items() if ev is stop_event]
        agents = [a for a in (_AGENTS.get(sid) for sid in sids) if a is not None]
    # Outside the lock, in this order: the flags first so a child that wakes on the Event already
    # sees one, and none may be attempted while holding a lock other threads take on their way out.
    for agent in agents:
        try:
            agent._interrupt_requested = True
        except Exception:  # noqa: BLE001 — one odd object must never strand the Event below
            logger.debug("stop registry: could not latch _interrupt_requested on a child", exc_info=True)
    stop_event.set()
    return bool(agents)


def sessions_for_events(events: list[threading.Event]) -> list[str]:
    """The session ids of the live children owning any of ``events`` (SOFT-3152).

    The join between the two halves of the cancel plumbing: the background pool knows a host's
    children only as Events (they are registered at LAUNCH, before a child has a session id), while
    everything a real teardown needs — the background runs, the in-flight model IO, the stop state the
    Agents panel reads — is keyed by session id. Identity comparison, since a ``threading.Event`` is
    hashed by identity and each child owns exactly one.
    """
    wanted = set(events)
    if not wanted:
        return []
    with _LOCK:
        return [sid for sid, event in _LIVE.items() if event in wanted]


def unregister(child_session_id: str) -> None:
    """Drop a child's entry once its run has returned (call from a ``finally``).

    The stop REQUEST is intentionally retained: a host that asked to stop a child
    needs to still see that it asked, even after the child is gone.
    """
    if not child_session_id:
        return
    with _LOCK:
        _LIVE.pop(child_session_id, None)
        # SOFT-3152: the agent index is scoped to the same window as `_LIVE` — there is nothing to
        # interrupt in a child whose run has returned. Dropped by SESSION ID, so a child sharing an
        # Event with a live sibling (concurrent resumes) cannot evict that sibling's binding on its
        # way out and silently disarm the mid-batch abort for it.
        _AGENTS.pop(child_session_id, None)


def request_stop(child_session_id: str, *, record: bool = True) -> bool:
    """Ask a live child to stop. Returns whether a live child was actually signalled.

    False means the child is not (or no longer) running in this process, so there
    was nothing to signal — the caller must not report that as a stop it caused.

    A stop is remembered ONLY when it reached a live child. Recording every attempt
    would grow ``_REQUESTED`` without bound: the gateway's interrupt path calls this
    for any session that misses ``_agents``, including ordinary host sessions, and
    ``unregister`` deliberately never clears the set. Remembering only real signals
    keeps it proportional to children actually stopped, and keeps the set's meaning
    ("children whose stop was requested") true rather than polluted with host ids.

    ``record=False`` delivers the same signal without remembering it as a REQUESTED stop: for a
    teardown nobody asked for (the background rail reaping a child past its deadline), which must
    keep its timeout semantics rather than read as a user stop.
    """
    if not child_session_id:
        return False
    with _LOCK:
        event = _LIVE.get(child_session_id)
        resources = tuple(_RESOURCES_BY_OWNER.get(child_session_id, {}).values())
        if event is None and not resources:
            return False
        if event is not None and record:
            _REQUESTED.add(child_session_id)
    # No callback or Event.set while holding `_LOCK`: a resource may wake a
    # monitor that immediately unregisters itself on another thread.
    if event is not None:
        signal_stop(event)
    for resource_event in resources:
        resource_event.set()
    return True


def register_resource(owner_session_id: str, resource_id: str, stop_event: threading.Event) -> None:
    """Index one independently-lived stop resource under owner and exact id."""
    if not owner_session_id or not resource_id:
        return
    with _LOCK:
        previous = _RESOURCES_BY_ID.get(resource_id)
        if previous is not None:
            previous_owner, previous_event = previous
            if previous_event is not stop_event:
                owner_resources = _RESOURCES_BY_OWNER.get(previous_owner)
                if owner_resources is not None:
                    owner_resources.pop(resource_id, None)
                    if not owner_resources:
                        _RESOURCES_BY_OWNER.pop(previous_owner, None)
        _RESOURCES_BY_ID[resource_id] = (owner_session_id, stop_event)
        _RESOURCES_BY_OWNER.setdefault(owner_session_id, {})[resource_id] = stop_event


def unregister_resource(owner_session_id: str, resource_id: str, stop_event: threading.Event) -> None:
    """Drop a resource only when owner, id, and Event identity still match."""
    with _LOCK:
        current = _RESOURCES_BY_ID.get(resource_id)
        if current != (owner_session_id, stop_event):
            return
        _RESOURCES_BY_ID.pop(resource_id, None)
        owner_resources = _RESOURCES_BY_OWNER.get(owner_session_id)
        if owner_resources is not None:
            owner_resources.pop(resource_id, None)
            if not owner_resources:
                _RESOURCES_BY_OWNER.pop(owner_session_id, None)


def request_resource_stop(resource_id: str) -> bool:
    """Signal exactly one resource outside the registry lock."""
    with _LOCK:
        current = _RESOURCES_BY_ID.get(resource_id)
        event = current[1] if current is not None else None
    if event is None:
        return False
    event.set()
    return True


def stop_requested(child_session_id: str) -> bool:
    """Whether a stop has been asked for, whether or not it has taken effect."""
    with _LOCK:
        return child_session_id in _REQUESTED


def is_live(child_session_id: str) -> bool:
    """Whether this process is still running the child's thread."""
    with _LOCK:
        return child_session_id in _LIVE


def live_session_ids() -> list[str]:
    """Every child whose thread this process is running now (the usage governor's walk, plan B)."""
    with _LOCK:
        return list(_LIVE)


def live_agent(child_session_id: str) -> Any | None:
    """The bound agent of a live child, or ``None`` (unbound, finished, or collected)."""
    with _LOCK:
        return _AGENTS.get(child_session_id) if child_session_id in _LIVE else None


def begin_winddown(child_session_id: str) -> bool:
    """Claim the right to run this child's ONE wind-down turn (SOFT-3118). Test-and-set.

    Returns True to exactly one caller, ever. False means a wind-down is already running or has
    already run, and the caller must not start another — a second bounded turn on a child that has
    already reported is the teardown loop this ticket rules out, and two turns driven concurrently on
    the same warm agent object would interleave on one message list.

    Both the check and both insertions happen under one lock hold, so two ``stop_delegation`` calls
    racing on the same child cannot both win.
    """
    if not child_session_id:
        return False
    with _LOCK:
        if child_session_id in _WINDDOWN_STARTED:
            return False
        _WINDDOWN_STARTED.add(child_session_id)
        _WINDDOWN_ACTIVE.add(child_session_id)
    return True


def finish_winddown(child_session_id: str) -> None:
    """The wind-down turn has returned (call from a ``finally``; also on the paths that never drove one).

    Clears only the ACTIVE marker. ``_WINDDOWN_STARTED`` is deliberately retained — see
    :func:`begin_winddown` — so this ends the "still running" claim without re-opening the door.
    """
    with _LOCK:
        _WINDDOWN_ACTIVE.discard(child_session_id)


def winding_down(child_session_id: str) -> bool:
    """Whether this child's wind-down turn is executing right now.

    Read by ``stop_delegation`` BEFORE its terminal check: the child's row is usually already stamped
    terminal by the time the wind-down runs, so a caller that trusted the row alone would report
    ``stopped`` while a turn is still in flight.
    """
    with _LOCK:
        return child_session_id in _WINDDOWN_ACTIVE


def winddown_started(child_session_id: str) -> bool:
    """Whether a wind-down was ever started for this child (running or finished)."""
    with _LOCK:
        return child_session_id in _WINDDOWN_STARTED


def stop_state(child_session_id: str) -> StopState:
    """The honest answer, which is the point of this module.

    ``stopping``      = asked, still running (cooperative interrupt not yet observed).
    ``winding_down``  = asked, its own run is over, and the bounded hand-back turn is executing
    (SOFT-3118). Sits BETWEEN stopping and stopped and outranks both: work is still in flight.
    ``stopped``       = asked, and nothing of the child is running any more.
    ``running``       = live, no stop asked.
    ``unknown``       = not tracked here (finished before this process saw it, or a
    child of a previous gateway generation).

    Callers MUST NOT collapse ``stopping`` or ``winding_down`` into ``stopped``: they are the
    distinctions the operator is missing today.
    """
    with _LOCK:
        live = child_session_id in _LIVE
        asked = child_session_id in _REQUESTED
        unwinding = child_session_id in _WINDDOWN_ACTIVE
    # Checked FIRST, and independent of `_LIVE`: the wind-down is driven on another thread after the
    # child's own run deregistered, so `live` is False for most of it. Ordering it after the `asked`
    # branch would report that window as "stopped".
    if unwinding:
        return "winding_down"
    if asked:
        return "stopping" if live else "stopped"
    return "running" if live else "unknown"


def forget(child_session_id: str) -> None:
    """Drop all trace of a child. For tests and for a host that has read the outcome."""
    with _LOCK:
        _LIVE.pop(child_session_id, None)
        _AGENTS.pop(child_session_id, None)  # SOFT-3152: by session id — see `unregister`
        _REQUESTED.discard(child_session_id)
        _WINDDOWN_ACTIVE.discard(child_session_id)
        _WINDDOWN_STARTED.discard(child_session_id)


def stop_fenced_emitter(emitter: object, stop_event: threading.Event | None) -> object:
    """Wrap an activity emitter so it drops beats once ``stop_event`` is set.

    A cooperative stop is only honored at the child's next kernel-loop head, so
    between the request and that head the child can still finish a tool call.
    Without this fence those beats keep painting into the parent's transcript
    *after* the user asked the child to stop — which reads as the stop having
    been ignored, and is the third acceptance point of SOFT-3071 #3.

    Returns ``emitter`` unchanged when there is no Event, so a non-delegated
    agent keeps the exact object it had (identity matters: callers compare
    against ``NOOP_EMITTER``).
    """
    if stop_event is None:
        return emitter

    def fenced(event: object) -> None:
        # Checked at emit time, not at wrap time: the Event is set later, by
        # another thread, which is the whole point.
        if stop_event.is_set():
            return
        emitter(event)  # type: ignore[operator]

    # `__wrapped__` (the functools convention) keeps the INHERITED emitter
    # recoverable. The delegation contract is that a child emits through the
    # enclosing turn's emitter *by reference* — obs3 (SOFT-1708) asserts exactly
    # that, and wrapping would otherwise make the inherited object unfindable and
    # the contract untestable. `unwrap_emitter` below is the reader.
    fenced.__wrapped__ = emitter  # type: ignore[attr-defined]
    return fenced


def unwrap_emitter(emitter: object) -> object:
    """The original emitter behind any number of stop fences.

    A grandchild's emitter is fenced once per generation (each layer checking its
    own child's Event, so stopping a parent also silences its descendants), hence
    the loop rather than a single `__wrapped__` read.
    """
    seen = 0
    while hasattr(emitter, "__wrapped__") and seen < 32:  # bound: never loop on a cycle
        emitter = emitter.__wrapped__  # type: ignore[attr-defined]
        seen += 1
    return emitter


def reset_for_tests() -> None:
    """Clear all state. Test-only: module state would otherwise leak across cases."""
    with _LOCK:
        _LIVE.clear()
        _REQUESTED.clear()
        _WINDDOWN_ACTIVE.clear()
        _WINDDOWN_STARTED.clear()
        _AGENTS.clear()
        _RESOURCES_BY_OWNER.clear()
        _RESOURCES_BY_ID.clear()
