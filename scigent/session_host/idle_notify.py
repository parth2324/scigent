"""IdleNotify — the web's session-lifetime notification rail (SOFT-2269).

Registered on ``CHILD_FINISHED`` and ``REVIEW_ESCALATED`` for the *app's*
lifetime by ``SessionHost.start()`` (not per turn), so a background delegation that finishes
(or an unattended wake that blocks) while the user sits idle produces a live nudge instead of silence.

**What this is not.** It is not a rendering of the outcome. The durable background-child fold +
assistant narration row remain the rendering; this publishes ONE ``session.notification`` frame that the frontend routes to a
toast/badge and never to the transcript. Streaming the narration from here instead would replay a
full ``created→deltas→completed`` lifecycle off the delivery thread, double-render against the folded
transcript, and leak a phantom partial bubble via a replaying publisher's in-flight buffer. SOFT-3071 did add that
lifecycle for the child rail — but from the WAKE TURN's own callbacks (``wake_stream.py``), which is
the one place that can emit deltas as they are produced and close out on the persisted row id.
Nothing about that belongs on a notification subscriber, and this class is unchanged by it.

⚠️ Still load-bearing, but read the scope carefully — SOFT-3071 narrowed it. Live wake-narration
rendering has now landed for the **child** rail: ``inject_child_turn`` asks the gateway's
``WakeStreamHook`` (``scigent/session_host/wake_stream.py``) for real callbacks, so a finished
background child's host narration streams onto that session's ``/stream`` instead of only appearing
on reload. This toast is still the only *live* surfacing for a conversation the user is not
currently watching — see the scope limit below. It is also still the
only thing that fires IMMEDIATELY: the narration cannot stream until the host's wake turn produces
tokens, which is the whole point of a nudge.

Three design constraints worth stating, because each one has a failure mode that is silent:

1. **Dedupe in memory, NEVER on a durable CAS.** The child rail's outbox ``drained_at`` CAS records
   that the FOLD was delivered and is the drainer's to consume, so a notifier gated on winning it
   would either never fire or steal the fold's claim. This class never touches it — reads or writes.
2. **Dedupe records DELIVERY, not intent.** The key is recorded only once a frame actually reached a
   queue, so a publish into a reconnect gap doesn't burn the event's one notification. Be precise
   about what that buys, because it is narrower than it looks: ``CHILD_FINISHED`` is in-process
   (SOFT-2536 made the child rail durable in the ``child_finished_events`` outbox, but deliberately
   did NOT re-publish on the topic to rehydrate — precisely because this guard is in-RAM and a fresh
   process would double-notify a panel already shown), so **most** events publish exactly once per
   process and a frame lost to a gap is lost regardless. Where a duplicate publication of the same
   identity does happen, this notifies once and suppresses the rest. It also means a lost nudge is a
   permanent, quiet loss, which is why the zero-enqueue case is worth a log line rather than a shrug.
3. **Route by lineage, not by asking who is listening.** Publishing to an unsubscribed session is a
   total no-op, so addressing every id on the session's ancestor chain lets whichever one holds an
   open stream pick the frame up. A delegate's own background work runs under its own session id,
   which is not the session the user is watching.

**Scope limit, stated plainly.** A frame published here reaches only a subscriber of the origin's
lineage; one that publishes to nobody records nothing and is never retried. The durable narration
+ the reload path remain the answer for everything else. The session-agnostic transport is
``scigent.delegation.updates_hub`` (the desktop core's subscriber), not this per-session rail.

The subscriber MUST be registered with ``async_=True`` — it reads the DB, and a sync subscriber runs
inline on the publishing thread (see ``scigent/pubsub/registry.py``'s convention note).
"""

from __future__ import annotations

import asyncio
import logging
import threading

from scigent.delegation.child_events import ChildFinishedEvent
from scigent.gateway.events import ReviewEscalatedEvent
from scigent.session_host.frames import EVT_NOTIFICATION
from scigent.session_host.publisher import FramePublisher, marshal_to_loop
from scigent.state.db import StateDB

logger = logging.getLogger(__name__)

# Log the first lineage-walk failure of an outage, then every Nth, so a sustained DB outage can
# not flood the log. Mirrors ``Topic._note_drop``'s ``_DROP_LOG_EVERY`` (scigent/pubsub/registry.py).
_FAILURE_LOG_EVERY = 64

KIND_CHILD = "child_finished"
KIND_REVIEW = "review_escalation"  # SOFT-2518: a BLOCKING reviewer outcome from an unattended wake


class IdleNotify:
    """Publishes one live ``session.notification`` per finished background child / review escalation.

    Args:
        hub: The app's SSE fan-out. Only ever touched via ``loop.call_soon_threadsafe``.
        loop: The host's event loop, captured by ``SessionHost.start()``. Frames are published on it.
        state_db: Used for the lineage up-walk only. Never for a delivery CAS.
    """

    def __init__(self, *, hub: FramePublisher, loop: asyncio.AbstractEventLoop, state_db: StateDB) -> None:
        self._hub = hub
        self._loop = loop
        self._state_db = state_db
        # (kind, id, target_session) — per-target so two streams that both legitimately match one
        # event (a delegate's tab and its host's tab) each get their own notification, rather than
        # the first one seen starving the other. One small tuple per finished event per server
        # lifetime; events arrive on a minutes-scale cadence, so this stays kilobytes.
        self._surfaced: set[tuple[str, str, str]] = set()
        # origin session id → its lineage chain. The chain is immutable (a session's
        # parent_session_id is set once at creation), so this is a pure memo, not a cache that can
        # go stale. It exists because the walk happens BEFORE the dedupe check — it has to, since
        # the dedupe key contains the target the walk produces — and duplicate publications of one
        # identity remain possible (concurrent publishers). Without the memo each duplicate is a full lineage walk, up to
        # 11 SELECTs. One entry per session seen.
        self._lineage: dict[str, list[str]] = {}
        self._lock = threading.Lock()
        self._consecutive_lineage_failures = 0
        # Set at ``SessionHost.close()`` BEFORE unsubscribing. Topic.publish snapshots its subscriber
        # list, so a call already entered runs to completion after unsubscribe returns, and the
        # async drain thread may still hold a queued backlog. Both must become no-ops before the
        # gateway disposes the StateDB engine.
        self._closed = threading.Event()

    def close(self) -> None:
        """Make every SUBSEQUENT invocation a zero-DB, zero-loop no-op.

        Deliberately not "and in-flight": ``_notify`` tests the flag once at entry, and ``Topic``
        exposes no way to stop or join a drain thread, so a call already past that check runs to
        completion. That is benign — the broad ``except`` below turns a disposed-engine read into
        one throttled WARNING — but the guarantee is unachievable until ``Topic`` grows a stop/join verb (SOFT-2339), so
        don't claim it.

        Called by ``SessionHost.close()`` BEFORE unsubscribing, and that order matters: ``Topic.publish``
        snapshots its subscriber list, so a call already entered runs to completion after
        ``unsubscribe`` returns, and the ``async_=True`` drain thread may still hold a queued
        backlog. Both must stop touching the DB before anything disposes its engine.
        """
        self._closed.set()

    # --- bus entry points -------------------------------------------------------------

    def on_child(self, event: ChildFinishedEvent) -> None:
        """``CHILD_FINISHED`` subscriber.

        ``ChildFinishedEvent`` carries no ``session_id``; ``parent_session_id`` is the delivery
        target, and it is walked up the lineage like any other origin so a background child spawned
        by a *delegate* of the watched session still reaches it. (Plain equality is not enough for an
        app-lifetime subscriber.)
        """
        self._notify(
            origin_session_id=event.parent_session_id,
            kind=KIND_CHILD,
            event_id=event.background_task_id,
            summary=event.summary,
        )

    def on_review_escalation(self, event: ReviewEscalatedEvent) -> None:
        """``REVIEW_ESCALATED`` subscriber (SOFT-2518).

        An unattended wake turn ended on a BLOCKING reviewer outcome; ``inject_turn`` ran under
        ``Callbacks.noop()`` so the block never streamed. Publish one ``session.notification`` carrying
        the ``severity`` so the frontend can style it distinctly from a routine child nudge. The
        event carries no ``run_id``; the dedupe identity is the ORIGINATING session + ``turn_id`` +
        the ``outcomes`` tags. Origin session is load-bearing: ``turn_id`` is per-agent-local (each
        session's counter starts at 0), and ``_notify``'s ``_surfaced`` key is keyed on the *ancestor*
        target, not the origin — so two sibling delegate children of one parent that both block on
        their own local ``turn_id`` would collide on ``(kind, "turn|outcome", parent)`` and the second
        (a real block) would be swallowed. Folding the origin in keeps them distinct."""
        self._notify(
            origin_session_id=event.session_id,
            kind=KIND_REVIEW,
            event_id=f"{event.session_id}|{event.turn_id}|{'|'.join(event.outcomes)}",
            summary=event.summary,
            severity=event.severity,
        )

    # --- internals --------------------------------------------------------------------

    def _notify(
        self, *, origin_session_id: str, kind: str, event_id: str, summary: str, severity: str | None = None
    ) -> None:
        if self._closed.is_set():
            return
        with self._lock:
            memoized = self._lineage.get(origin_session_id)
        try:
            # list() the lazy walk INSIDE the try: the walk is a generator, so its DB reads happen
            # on iteration — constructing it can't raise. Materializing here also keeps those reads
            # off the loop thread that _publish_and_mark runs on.
            targets = memoized if memoized is not None else list(self._state_db.session_ancestors(origin_session_id))
            # Reset on success so the FIRST failure of every outage logs. A monotonic counter would
            # make a second, later outage silent for up to _FAILURE_LOG_EVERY-1 events if an earlier
            # transient one had already walked it past a multiple of the interval. Under the same
            # lock as the increment below: one field, one story about who guards it.
            with self._lock:
                self._consecutive_lineage_failures = 0
                self._lineage[origin_session_id] = targets
        except Exception:  # noqa: BLE001 — a notification is a nudge; never perturb the emitter
            # WARNING, not debug: SCIGENT configures no logging handlers, so `debug` reaches nobody in
            # any deployment (logging.lastResort is WARNING). These failures are systemic when they
            # happen — an exhausted pool, a restarted Postgres, or a refactor that broke this
            # call — so the rail would go permanently silent with zero operator signal. Throttled
            # like Topic's drop counter so a sustained outage can't flood the log.
            with self._lock:  # the two topics have separate drain threads, so this RMW really races
                self._consecutive_lineage_failures += 1
                failures = self._consecutive_lineage_failures
            if failures == 1 or failures % _FAILURE_LOG_EVERY == 0:
                logger.warning(
                    "web notify: lineage walk failed (consecutive_failures=%d) for session=%s — no nudge for this event",
                    failures,
                    origin_session_id,
                    exc_info=True,
                )
            return
        for target in targets:
            key = (kind, event_id, target)
            with self._lock:
                if key in self._surfaced:
                    continue
            data = {"conversation_id": target, "kind": kind, "run_id": event_id, "summary": summary}
            # SOFT-2518: severity rides only when set (the review-escalation rail); the child rail
            # omits it, so the existing {conversation_id, kind, run_id, summary} shape is unchanged there.
            if severity is not None:
                data["severity"] = severity
            # The dedupe key is recorded by the loop-side callable, so it reflects delivery rather
            # than intent (see the module docstring). Passing positional args rather than closing
            # over the event keeps the queued handle from pinning the whole event.
            marshal_to_loop(self._loop, self._publish_and_mark, key, data)

    def _publish_and_mark(self, key: tuple[str, str, str], data: dict) -> None:
        """Runs ON the loop. Records the dedupe key only if the frame reached a live subscriber.

        Re-checks the key before publishing, which is what actually makes the dedupe atomic:
        ``_notify`` tests it on a topic drain thread, but the ``add`` happens here, one
        ``call_soon_threadsafe`` hop later. Two ``_notify`` calls for the same key closer together
        than that hop would BOTH pass the first check and both publish a duplicate frame. The two
        topics have their own drain threads, so this is reachable rather than theoretical.
        Both the check and the add run on the single loop thread, so together they are atomic.
        """
        with self._lock:
            if key in self._surfaced:
                return
        if self._hub.publish(data["conversation_id"], EVT_NOTIFICATION, data) > 0:
            with self._lock:
                self._surfaced.add(key)
