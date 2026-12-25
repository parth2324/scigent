"""Stream a delegated child's own run to its own SSE channel (SOFT-3017).

:class:`SessionHost` registers :class:`ChildStreams` as the child-stream factory
(``scigent/delegation/child_streams.py``); the delegation layer then binds the returned ``Callbacks`` to
the child agent, so the child's text and response-group acks flow to the CHILD's session (thinking is PR #775's rail, not wired here) —
the one its Agents-panel row links to, which previously carried nothing but heartbeats for the whole
delegation.

**Why the child's own callbacks rather than a host-turn observer.** The first cut of SOFT-3017
published a child's cards from ``activity_observer``, which is scoped to the HOST's turn. Two
things follow from that scope and neither is fixable inside it:

* ``delegate_task`` at depth 0 defaults to ``background=True`` — the interactive host stays free to
  chat — so the child runs on a daemon thread for minutes and OUTLIVES the host's turn. A per-turn
  observer settles it (or drops its cards) while it is still working.
* The response group had to be re-derived from the child's transcript, duplicating the rule
  ``messages_to_items`` owns. Here it arrives for free: the child's own ``on_input_consumed`` carries
  its real ``messages.id``, so the group is ``resp_row_<child row>`` — precisely what its persisted
  rows project under, which is the identity the frontend's live-vs-reloaded dedupe needs.

SOFT-3116 hardens this lifetime seam: every consumed child turn owns an immutable response id,
round close advances a turn watermark and emits a marked replay-only boundary, release retires the
callbacks before its ordinary terminal, and every accepted warm or cold resume installs a fresh
binding seeded from the child's rehydrated turn id.

.. warning::
   A parked tool result is not guaranteed to fold live into the original tool card. The
   auto-wake has no terminal activity beat carrying that old call id, so durable items are
   authoritative only after refresh, rebind, or reload; true child release sends the ordinary
   terminal that settles the parked card. During the wake turn, the current-turn snapshot filter may
   also omit the parked card briefly, and opening a later response can transiently render the still-
   unresolved earlier card as having no output until its result, refresh, rebind, reload, or release.
   Adding a live old-call result transition requires durable wake correlation and a new terminal emit
   rail, outside SOFT-3116.

   A separate pre-existing limitation remains: if a delegated child session simultaneously runs a
   direct web turn, both app-scoped subscribers can render activity for that session.

TOOL CARDS still ride the ``ACTIVITY`` topic, because only a beat carries ``call_id``/args/result. The
subscriber here is APP-scoped, not turn-scoped, and publishes a beat to its emitting session's channel
using that child's holder — so a card's lifetime matches the child's too. A child with no registered
holder is ignored, which is what keeps the host's own beats (and the reviewer's synthetic ones) on the
host's stream, where they belong.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from scigent.kernel.activity import ACTIVITY, ActivityEvent
from scigent.kernel.callbacks import Callbacks
from scigent.session_host.activity import (
    _CallIdCorrelator,
    child_spawned_delta,
    trace_card_drop,
    translate_beat,
)
from scigent.session_host.frames import EVT_RESPONSE_COMPLETED, EVT_SESSION_STATUS
from scigent.session_host.publisher import FramePublisher, marshal_to_loop
from scigent.session_host.turns import streaming_callbacks

logger = logging.getLogger(__name__)


class ChildStreams:
    """Per-child ``Callbacks`` + the app-scoped ACTIVITY subscriber that renders their tool cards.

    One instance per app, created in ``SessionHost.start()`` (where the loop exists) and registered as the
    delegation layer's child-stream factory. Thread-safe: ``open`` runs on whichever thread spawned the
    child (a host turn's worker, or the daemon thread of a backgrounded delegation), ``release`` on the
    thread that stamped the child terminal, and ``on_activity`` on the topic's drain thread.
    """

    def __init__(self, hub: FramePublisher, loop: asyncio.AbstractEventLoop) -> None:
        self._hub = hub
        self._loop = loop
        self._lock = threading.Lock()
        # child_session_id -> (resp_holder, correlator). Bounded by live delegations: every terminal
        # path releases the entry, while a round boundary deliberately keeps it registered.
        self._children: dict[str, tuple[dict, _CallIdCorrelator]] = {}

    # --- the delegation-layer seam ---------------------------------------------------------------

    def open(self, child_session_id: str, *, initial_highest_observed_turn_id: int = 0) -> Callbacks:
        """Build the child's callbacks and register it for card rendering.

        ``text=""`` because the child's user row is its BRIEF, which
        ``streaming_callbacks.on_consumed`` echoes as the optimistic bubble text — the brief is already
        persisted as that row, so the reload shows it and the live frame need not carry a copy.
        """
        # `multi_round=True`: one binding serves every run until release, and accepted resumes replace
        # retired warm callbacks or cold no-op callbacks with a fresh seeded binding. Without this
        # mode, round 2+ silently early-returned in
        # `on_input_consumed`, so no `response.completed` closed round 1 and no `response.created`
        # opened round 2. The (since removed) SSE replay buffer never cleared its round-1 turn, and a client subscribing
        # replayed the whole concatenated transcript as one delta under round 1's group — while /items
        # projected each round's persisted rows under their own groups. Both rendered, and the
        # duplication only cleared on process restart (the buffer is process-local).
        callbacks, holder = streaming_callbacks(
            self._hub,
            child_session_id,
            self._loop,
            "",
            multi_round=True,
            initial_highest_observed_turn_id=initial_highest_observed_turn_id,
        )
        with self._lock:
            self._children[child_session_id] = (holder, _CallIdCorrelator())
        marshal_to_loop(
            self._loop,
            self._hub.publish,
            child_session_id,
            EVT_SESSION_STATUS,
            {"status": "running", "conversation_id": child_session_id},
        )
        return callbacks

    def release(self, child_session_id: str) -> None:
        """Settle the child's stream and drop its state. Idempotent.

        Called at the child's terminal chokepoints, so "settled" here means the child really is done —
        unlike the host-turn teardown the first cut used, which fired while a backgrounded child was
        still working.
        """
        with self._lock:
            entry = self._children.pop(child_session_id, None)
            if entry is None:
                return
            holder, _correlator = entry
            retire = holder.get("retire")
            resp_id = retire() if retire is not None else holder.get("resp_id")
            if resp_id is not None:
                marshal_to_loop(
                    self._loop,
                    self._hub.publish,
                    child_session_id,
                    EVT_RESPONSE_COMPLETED,
                    {"response": {"id": resp_id, "status": "completed"}},
                )
            marshal_to_loop(
                self._loop,
                self._hub.publish,
                child_session_id,
                EVT_SESSION_STATUS,
                {"status": "idle", "conversation_id": child_session_id},
            )

    def on_child_spawned(self, child_session_id: str, parent_session_id: str, persona: str) -> None:
        """A delegate's ``sessions`` row now exists — put its card on the PARENT's Agents panel NOW.

        The delegation layer calls this from its sole child-construction site, one statement after the
        constructor that INSERTed the row (``spawn.py::_run_one_brief`` ->
        ``child_streams.notify_child_spawned``). The panel is a read over exactly that row, so this is
        the earliest honest moment to show it — and until this hook the panel had no way to learn of
        it. The only live push was ``activity.py::child_session_delta``, gated on a ``"starting"``
        ACTIVITY beat, so the row appeared no sooner than the child's FIRST TOOL CALL; a child that
        spent 20s thinking, or answered with no tools at all, waited out ``SubagentsPanel``'s 15s
        ``TREE_POLL_MS`` instead.

        Note the direction: this publishes to ``parent_session_id``, unlike every other method here.
        The Agents panel listing a session's children belongs to the HOST — the same asymmetry
        ``activity_observer``'s ``_observe_panel`` half carries. It needs no registered holder and
        touches none: a side-panel frame has no response group and is not a transcript block boundary,
        so there is nothing to correlate it against. That is also why it is safe HERE, ahead of the
        ``open`` call that registers the child.

        Why this seam rather than a synthetic ACTIVITY beat, which would have reused the existing
        ``child_session_delta`` rail end to end:

        * ``ACTIVITY`` is process-global with unrelated consumers. The CLI's
          ``_make_child_activity_subscriber`` renders EVERY child beat into its thinking box without
          filtering on status, so a synthetic beat would print a phantom step for headless users —
          who are meant to be unaffected by a web display fix.
        * ``activity_observer`` — the only subscriber that publishes a panel delta — is scoped to
          the HOST's TURN, and ``delegate_task`` defaults to ``background=True`` at depth 0, so the
          child can be constructed after that observer has already torn down. This class of bug is
          exactly why this module exists (see the module docstring); a fix built on the turn-scoped
          rail would inherit it. ``ChildStreams`` is app-scoped and cannot.

        Never raises on its own account; ``notify_child_spawned`` also swallows, so a failure here can
        never break the delegation it is describing.
        """
        marshal_to_loop(
            self._loop,
            self._hub.publish,
            parent_session_id,
            *child_spawned_delta(parent_session_id, child_session_id, persona),
        )

    # --- reads a cold-mount snapshot needs ---------------------------------------------------------
    # No production caller since the web snapshot route was removed (2026-12-22). Kept together with
    # ``session_host.activity.active_tool_calls`` for a Qt cold-mount card (docs/WEB_REMOVAL.md s8).

    def response_id_for(self, child_session_id: str) -> str | None:
        """The group this child's live cards are streaming under, for the cold-mount snapshot.

        The snapshot and the live tail therefore read ONE value rather than deriving it twice — the
        single-owner rule that stops a hydrated card and its completion frame landing in different
        groups. ``None`` when the child is not streaming (no live turn of its own).
        """
        with self._lock:
            entry = self._children.get(child_session_id)
            if entry is None:
                return None
            holder, _correlator = entry
            current_or_last = holder.get("current_or_last_response_id")
            return current_or_last() if current_or_last is not None else holder.get("resp_id")

    def close_round(self, child_session_id: str, through_turn_id: int | None = None) -> None:
        """SOFT-3116: close the child's current response group without unregistering.

        Publishes ``response.completed`` for the currently open ``resp_id`` (which clears the child's
        a replaying publisher's in-flight buffer), and resets ``bubble_committed`` / ``resp_id`` so the NEXT
        round opens a fresh group anchored on its own user row. The entry itself STAYS in
        ``_children`` — so subsequent activity beats (a wake's tool cards) still route to the child's
        SSE stream instead of being ignored as unregistered.

        Called by the delegation layer at the END of each ``run_conversation`` for a child, so a
        round that finishes without a following one starting (the park case) clears its buffer at
        that moment rather than leaking it until ``release`` fires at the child's terminal
        chokepoint. Idempotent and never raises — a display-rail flush must never break a delegation.
        """
        with self._lock:
            entry = self._children.get(child_session_id)
            if entry is None:
                return
            holder, _correlator = entry
            close = holder.get("close_current_round")
            if close is None:
                return
            try:
                close(through_turn_id=through_turn_id)
            except Exception:  # noqa: BLE001 — a display-rail flush must never break a delegation
                pass

    def is_streaming(self, child_session_id: str) -> bool:
        """Is a delegated run live for this session right now? The snapshot's ``running`` verdict.

        Presence here IS the signal: a delegate holds no gateway lock (it runs outside ``lock_for``), so
        ``is_running`` is meaningless for one, and a snapshot reporting ``idle`` while the child's stream
        reports ``streaming`` makes the frontend settle the turn and DROP its retained cards.
        """
        with self._lock:
            return child_session_id in self._children

    # --- the app-scoped card subscriber ----------------------------------------------------------

    def on_activity(self, event: ActivityEvent) -> None:
        """Publish a registered child's tool card to its OWN stream. Never raises.

        Ignores every beat from a session with no registered holder — the host's own beats, the
        reviewer's synthetic ones, and any child whose platform never opened a stream — so this cannot
        move a card off the transcript it belongs to.

        **A card is a reasoning-section boundary, and on this rail the server has to say so.** The
        frontend reducer closes its open section on a tool frame, but it cannot reorder a delta it
        never received: ``turns.py`` coalesces thinking to ``_REASONING_FLUSH_CHARS`` (240), so a
        shorter pre-tool thought is still sitting in ``reasoning_buf`` when the card ships. This
        matters MORE for a child than for the host, because ``close_thinking`` is only ever called
        by ``SessionHost``'s turn runner (``host.py``) for a session's OWN turn — never for a child holder — so
        without this boundary a child's thought waits for ``close_current_round`` at round end and
        every thought in the round concatenates into one delta published after all of that round's
        cards, under a single ``reasoning.started``.

        Flushing BEFORE the publish is what buys the ordering: both ride ``marshal_to_loop`` from
        this thread, so their order relative to each other holds. Order against the child's
        worker-thread reasoning deltas does NOT — this subscriber pays a drain hop, the
        two-producer race documented in ``activity_observer``'s closing note (SOFT-3154).

        Only a REAL card is a boundary: ``translate_beat`` returning ``None`` (reviewer beats,
        unmatched ends) publishes nothing, so it must not close a section nothing will visibly
        interrupt.

        The call is GUARDED because ``close_reasoning`` is a foreign callable invoked from the
        ACTIVITY drain thread ahead of the publish: a raise would be caught by ``Topic``'s drain
        and would take the card down with it, falsifying this docstring's "Never raises" (which
        the unguarded first cut did). No raise is reachable today — ``marshal_to_loop`` returns
        ``False`` rather than raising on a closed loop, and ``pub_reasoning``'s queued callback
        wraps its own publish — so this is defence-in-depth over a cross-module contract, NOT a fix
        for an observed failure. Deliberately not mirrored onto ``activity.py::_observe_card`` or
        ``elicitation.py``, which carry the same unguarded shape: nothing is known to fail there
        either, and widening it would be shared machinery built on a hypothetical.
        """
        with self._lock:
            entry = self._children.get(event.session_id)
            if entry is None:
                # Ignored by design (host beats, reviewer beats, children whose platform opened no
                # stream), so this can never be an unconditional warning — it would fire for most
                # beats in the process. Under the opt-in trace it is the FIRST thing you want when a
                # child's cards are missing wholesale: it separates "the beat never routed here" from
                # "it routed here and a later gate refused it".
                trace_card_drop("child", "unregistered", event)
                return
            holder, correlator = entry
            resolve_activity = holder.get("resolve_activity")
            resp_id = resolve_activity(event.turn_id) if resolve_activity is not None else None
            if resp_id is None:
                # A card this child OWNS is being discarded. Say so, with the three values that
                # decide which gate closed. A NEWER generation no longer lands here — that is the
                # ordinary inside-a-round shape and it adopts the open response — and neither does a
                # generation belonging to the open round. What remains is narrow: a retired holder,
                # or a generation whose round closed without leaving a response to attribute it to.
                #
                # WARNING rather than debug, deliberately: SCIGENT configures no logging handlers, so
                # `debug` reaches nobody in any deployment (`logging.lastResort` is WARNING), and a
                # line whose only job is telling an operator why a tool step never appeared cannot be
                # invisible in the deployment where that question gets asked. It cannot flood either
                # — an UNREGISTERED session returns above without reaching here, so this fires only
                # for a child that really is streaming and really did lose a card.
                logger.warning(
                    "child tool card dropped for session %s: beat turn_id=%s not resolvable against "
                    "current_turn_id=%s highest_observed_turn_id=%s (tool=%s call_id=%s status=%s)",
                    event.session_id,
                    event.turn_id,
                    holder.get("current_turn_id"),
                    holder.get("highest_observed_turn_id"),
                    event.tool_name,
                    event.call_id,
                    event.status,
                )
                return
            frame = translate_beat(event, correlator, resp_id)
            if frame is None:
                # Routine for a reviewer beat or an end beat with no matching start, which is why it
                # is trace-only rather than a warning. It is still a card the user does not get.
                trace_card_drop("child", "no-frame", event, resp_id=resp_id)
                return
            # Boundary before publish — see the docstring for why, and for why it is guarded.
            close_reasoning = holder.get("close_reasoning")
            if close_reasoning is not None:
                try:
                    close_reasoning()
                except Exception:  # noqa: BLE001 — a display-rail flush must never drop a card
                    # WARNING, not debug: no raise is reachable today, so one here means a
                    # cross-module contract broke. Unguarded, ``Topic``'s drain logged this at
                    # ERROR with a traceback — swallowing it quietly would be a net loss.
                    logger.warning("child reasoning flush failed for session %s", event.session_id, exc_info=True)
            marshal_to_loop(self._loop, self._hub.publish, event.session_id, *frame)


@contextmanager
def child_streams(hub: FramePublisher, loop: asyncio.AbstractEventLoop) -> Iterator[ChildStreams]:
    """Register child streaming for the app's lifetime, and unregister on teardown.

    Mirrors how ``IdleNotify`` and ``WakeDrainSubscriber`` are wired in ``SessionHost.start()``: host-scoped,
    because a backgrounded delegation outlives any single turn.
    """
    from scigent.delegation.child_streams import set_child_stream_factory

    streams = ChildStreams(hub, loop)
    ACTIVITY.subscribe(streams.on_activity, async_=True)  # writes to a socket; must not run inline
    set_child_stream_factory(streams.open, streams.release, streams.close_round, streams.on_child_spawned)
    try:
        yield streams
    finally:
        set_child_stream_factory(None, None, None, None)
        ACTIVITY.unsubscribe(streams.on_activity)
