"""Live-stream seam for delegated children (SOFT-3017).

A delegated child has always run with ``Callbacks.noop()`` — "children don't stream to the user",
which was true when a child had no viewable session. It does now: the web Agents panel links to the
child's own transcript, and a user watching it saw nothing but heartbeats for the whole delegation.

This module is the injection point that fixes that WITHOUT the delegation layer importing a platform.
A platform registers a factory; :func:`child_stream_callbacks` hands the delegation layer a
``Callbacks`` bound to the CHILD's session, or ``None`` when no platform registered one (the CLI,
campaigns, every headless caller — unchanged behaviour by construction).

Why the child's own ``Callbacks`` is the right seam rather than a host-side relay:

* **Lifetime.** The callbacks object is attached to the child agent, so it lives exactly as long as
  the child does. A backgrounded delegation (``delegate_task``'s DEFAULT at depth 0) runs on a daemon
  thread for minutes and OUTLIVES the host's turn — so anything scoped to that turn structurally
  cannot serve it. This is scoped to the child.
* **Response identity, for free.** The child's own ``_persist_and_ack`` fires ``on_input_consumed``
  with its real ``messages.id``, so the platform opens ``resp_row_<child row>`` — the id the child's
  persisted rows genuinely project under. No transcript scan, no second copy of the grouping rule, and
  every consumed turn opens its own immutable group. The platform's round watermark rejects delayed
  activity from borrowing a newer response.
* **It covers every round.** Initial and revision runs share one live binding; every accepted warm or
  cold resume replaces the retired/no-op callbacks with a fresh binding seeded from the rehydrated
  turn id.

Registration is process-global and last-writer-wins, mirroring the ``ACTIVITY`` / ``CHILD_FINISHED``
topics: one session host per process owns it.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from scigent.kernel.callbacks import Callbacks

logger = logging.getLogger(__name__)

ChildStreamFactory = Callable[..., Callbacks | None]
"""``child_session_id -> Callbacks streaming to that session``, or ``None`` to leave it un-streamed."""

ChildStreamRelease = Callable[[str], None]
"""``child_session_id -> ()``: drop whatever per-child state the factory allocated."""

ChildStreamCloseRound = Callable[..., None]
"""``child_session_id -> ()``: end the current round's response group WITHOUT unregistering. Called by
the delegation layer after each ``run_conversation`` for a child, so a round that finishes without a
following one starting (the park case) clears its buffer at that moment rather than leaking it until
``release`` fires. The entry stays registered so subsequent activity beats keep rendering."""

ChildStreamSpawned = Callable[..., None]
"""``(child_session_id, parent_session_id, persona) -> ()``: this child's ``sessions`` row now EXISTS.

Fired once per spawn, from the delegation layer's sole ``ScigentAgent`` construction site, at the first
instant the row is readable. The desktop Agents panel is a read over exactly that row
(``child_sessions`` -> ``list_child_sessions(spawn_kind='delegate')``), and until this hook it had no
live edge to learn the row had appeared: the only push was an ACTIVITY-beat delta, which needs the
child's FIRST TOOL CALL, so a child that thought for 20s — or answered with no tools at all — showed
up on the 15s poll instead. The row is what the panel renders, so the row's creation is what the
panel should hear about.

Registered alongside the factory because it shares the factory's two defining properties: it is
APP-scoped (a backgrounded delegation outlives the host turn that launched it, so nothing turn-scoped
can serve it) and it is INERT for every caller that registered nothing (the CLI, campaigns, headless).
"""

_lock = threading.Lock()
_factory: ChildStreamFactory | None = None
_release: ChildStreamRelease | None = None
_close_round: ChildStreamCloseRound | None = None
_spawned: ChildStreamSpawned | None = None


def set_child_stream_factory(
    factory: ChildStreamFactory | None,
    release: ChildStreamRelease | None = None,
    close_round: ChildStreamCloseRound | None = None,
    spawned: ChildStreamSpawned | None = None,
) -> None:
    """Register (or clear, with ``None``) the platform's child-stream factory.

    Called once by ``SessionHost.start()`` (cleared by ``close()``). ``release`` is invoked at the child's terminal chokepoints so
    the platform can reclaim per-child state; omit it if the factory allocates none. ``close_round``
    (SOFT-3116, extending SOFT-3017) is invoked after each ``run_conversation`` for a child so a park-then-wait
    round clears a replaying publisher's per-turn buffer without unregistering the entry — subsequent
    activity beats (a wake's tool cards) still route through the registered entry.

    ``spawned`` is invoked once at the child's row-creation instant so the parent's Agents panel can
    render the row immediately instead of on its 15s poll; omit it (the default) to keep that push off.
    It is a trailing keyword-defaulted parameter so every existing three-or-fewer-argument registration
    — including the test doubles that pass ``(factory, release)`` — is byte-compatible.
    """
    global _factory, _release, _close_round, _spawned
    with _lock:
        _factory = factory
        _release = release
        _close_round = close_round
        _spawned = spawned


def child_streams_enabled() -> bool:
    """Has a platform registered a factory? Check this BEFORE touching the child, not after.

    The seam's safety claim is that an unregistered process is byte-identical to before, and that only
    holds if the un-streamed path evaluates NOTHING new — including the argument. A first cut called
    ``child_stream_callbacks(child.session_id)`` unconditionally, so every headless spawn gained an
    attribute read it never had; two delegation tests whose double had no ``session_id`` crashed, and CI
    was falsifying the claim rather than reporting fixture drift.
    """
    with _lock:
        return _factory is not None


def child_stream_callbacks(
    child_session_id: str,
    *,
    initial_highest_observed_turn_id: int = 0,
) -> Callbacks | None:
    """The ``Callbacks`` a child's run should use, or ``None`` for the un-streamed default.

    Never raises: a platform whose factory fails must degrade to a silent (but correct) delegation
    rather than break the host's turn — the child's WORK is the load-bearing thing here, its live
    rendering is not.
    """
    with _lock:
        factory = _factory
    if factory is None:
        return None
    try:
        if initial_highest_observed_turn_id > 0:
            return factory(
                child_session_id,
                initial_highest_observed_turn_id=initial_highest_observed_turn_id,
            )
        return factory(child_session_id)
    except Exception:  # noqa: BLE001 — a live-rendering failure must never break a delegation
        logger.warning("child stream factory failed for %s; the child runs un-streamed", child_session_id)
        return None


def child_spawn_hook_registered() -> bool:
    """Has a platform registered a ``spawned`` hook? Check this BEFORE touching the child.

    The sibling of :func:`child_streams_enabled`, and separate from it on purpose: that one probes
    ``_factory`` (the STREAMING binding), this one probes ``_spawned`` (the panel-row push). A
    platform may register either without the other — the setter's trailing parameters are
    keyword-defaulted precisely so an older 2-arg registration still works — so testing the wrong
    global would let a headless caller evaluate the child anyway, which is the whole failure this
    guard exists to prevent.
    """
    with _lock:
        return _spawned is not None


def notify_child_spawned(child_session_id: str, parent_session_id: str, persona: str) -> None:
    """A delegated child's ``sessions`` row exists: tell the platform, so the PARENT can render it now.

    Idempotent from the platform's side (the frontend applies the resulting frame as a PATCH over its
    child-list cache) and inert when no platform registered a ``spawned`` hook.

    **The caller owns the headless invariant, not this function.** Reaching here at all means the
    caller already evaluated ``child_session_id``, so the "evaluate NOTHING new" rule this module
    exists to honour (:func:`child_streams_enabled`) cannot be enforced from inside. Gate the call on
    :func:`child_spawn_hook_registered` and read the id with ``getattr(..., None)`` — see the call
    site in ``spawn._run_one_brief``. An earlier cut of this hook passed ``child.session_id``
    unguarded and silently reintroduced the exact AttributeError that broke CI for
    ``child_stream_callbacks``; the review that caught it is why this paragraph exists.

    Never raises. The row push is a display rail; the child's WORK is the load-bearing thing, exactly
    as for :func:`release_child_stream` and the ``on_session_id`` sink beside the call site.

    Parameters
    ----------
    child_session_id
        The child's freshly created session id — the id its Agents-panel row is keyed by.
    parent_session_id
        The delegating host. The panel is a read over the HOST's children, so this is both the SSE
        stream the frame goes to and the cache key it patches.
    persona
        The child's resolved ``active_agent_id``. Carried so the new row names the worker straight
        away rather than rendering nameless until the first poll fills it in.
    """
    with _lock:
        spawned = _spawned
    if spawned is None:
        return
    try:
        spawned(child_session_id, parent_session_id, persona)
    except Exception:  # noqa: BLE001 — a panel row push must never break a delegation
        logger.debug("child spawn notification failed for %s", child_session_id, exc_info=True)


def close_child_stream_round(
    child_session_id: str,
    through_turn_id: int | None = None,
) -> None:
    """SOFT-3116: end the child's current response group without unregistering.

    Called by the delegation layer after each ``run_conversation`` returns for a child. Publishes the
    round's ``response.completed`` so a replaying publisher's per-turn buffer for the child clears at that
    moment (before the next round opens or the delegate parks), rather than leaking accumulated text
    until ``release`` fires at the child's terminal chokepoint. The entry stays registered so
    subsequent beats (a wake's tool cards) still route through it. Idempotent; never raises.
    """
    with _lock:
        close = _close_round
    if close is None:
        return
    try:
        if through_turn_id is None:
            close(child_session_id)
        else:
            close(child_session_id, through_turn_id=through_turn_id)
    except Exception:  # noqa: BLE001 — a display-rail flush must never break a delegation
        logger.debug("child stream close_round failed for %s", child_session_id, exc_info=True)


def release_child_stream(child_session_id: str) -> None:
    """Release the platform's per-child stream state. Idempotent; never raises.

    Called from terminal outcome, interrupted, and parked-wake delivery paths, so the stream state
    matches the live child lifetime by construction rather than by a timer.
    """
    with _lock:
        release = _release
    if release is None:
        return
    try:
        release(child_session_id)
    except Exception:  # noqa: BLE001 — teardown of a display rail must never break the delegation
        logger.debug("child stream release failed for %s", child_session_id, exc_info=True)
