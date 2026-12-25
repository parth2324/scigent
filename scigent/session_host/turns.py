"""Run a gateway turn on a worker thread under the gateway's per-session lock."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from scigent.gateway.contract import Gateway
from scigent.gateway.ingress import SessionLifecycleToken
from scigent.gateway.runner import GatewayContext
from scigent.kernel.agent import ResultDict
from scigent.kernel.callbacks import Callbacks, InputConsumed

# The wire-event-type constants (EVT_*) live in scigent.session_host.frames (the wire-shape home)
# so every emitter/observer shares one definition.
from scigent.session_host.frames import (
    EVT_INPUT_CONSUMED,
    EVT_REASONING_DELTA,
    EVT_REASONING_STARTED,
    EVT_RESPONSE_COMPLETED,
    EVT_RESPONSE_CREATED,
    EVT_SESSION_PHASE,
    EVT_TEXT_DELTA,
    message_item_id,
    messages_to_items,
    response_group_id,
    session_phase_event,
    user_bubble_event,
)
from scigent.session_host.publisher import FramePublisher, marshal_to_loop

logger = logging.getLogger(__name__)

# SOFT-3017: how many chars of thinking buffer before one `reasoning_text.delta` goes out. Sized to
# keep frames-per-turn in the dozens rather than the thousands (`FramePublisher`'s per-subscriber queue is 256
# and drop-OLDEST, so reasoning spam evicts answer frames) while staying imperceptible for a prose
# rail — a section always flushes at its boundary, so nothing is ever held back longer than a thought.
_REASONING_FLUSH_CHARS = 240


@dataclass(frozen=True, slots=True)
class TurnOutcome:
    """What ``run_turn_blocking`` returns: the kernel result plus the *persisted*
    wire ids the web adapter needs so its terminal SSE frames carry the SAME ids
    the reload path (``/items``) will serve. A reconnect re-hydration dedupes by
    item id (SOFT-1865); if the live terminal message used a synthetic id it would
    double-render beside the reloaded row.

    The ids are read from the transcript tail **inside the per-session lock**, so a
    concurrent same-session turn (e.g. a daemon wake, ``inject_turn``) can't append
    a row between the turn finishing and the read — which would otherwise make the
    max-id row belong to the wrong turn. ``None`` fields occur only on an empty
    transcript or a read failure (logged); a turn that persists no rows on a session
    with history yields the previous turn's stale ids, which is the residual
    mechanism tracked by SOFT-2668. The adapter falls back to a synthetic id when
    the fields are ``None``.
    """

    result: ResultDict
    terminal_item_id: str | None
    resp_group_id: str | None
    anchor_item_id: str | None


def run_turn_blocking(
    gateway: Gateway,
    session_id: str,
    text: str,
    callbacks: Callbacks | None = None,
    activity_cm: AbstractContextManager[None] | None = None,
    resolved_attachment_blocks: list[dict[str, Any]] | None = None,
    lifecycle_token: SessionLifecycleToken | None = None,
    load_only: bool = False,
) -> TurnOutcome:
    """Run a gateway turn with per-session locking, returning the result + persisted ids.

    Returns a :class:`TurnOutcome`: the concrete ``ResultDict`` plus the persisted wire
    ids read from the transcript tail **while the lock is still held**.

    ``activity_cm`` is the per-turn ``activity_observer`` context (SOFT-1831).
    It is entered INSIDE the per-session lock so the observer's lifetime nests
    within the turn's: it deregisters before the lock is released, closing the
    window where ``is_running`` (a non-blocking lock probe) reports idle while a
    just-finished turn's observer is still registered — otherwise a back-to-back
    same-session turn's tool beats would be published by the stale observer under
    a completed ``resp_id``. Defaults to a no-op so non-web callers are unchanged.

    Args:
        gateway: ScigentGateway (in-process; ps7-d retired the RemoteGateway path)
        session_id: Session ID to acquire lock for
        text: User message text
        callbacks: Optional callbacks for the turn
        activity_cm: Optional per-turn activity-observer context, entered under the lock
        resolved_attachment_blocks: Already-RESOLVED content blocks for this turn (SOFT-2835 A3a) —
            the caller (``post_event``) resolves via A3b's ``resolve_attachment_block``
            BEFORE calling this function, off the event loop; this function never touches
            the filesystem itself.

    Returns:
        TurnOutcome with the ResultDict and the turn's persisted wire ids.
    """
    ctx = GatewayContext(
        session_id=session_id,
        text=text,
        resolved_attachment_blocks=resolved_attachment_blocks,
        lifecycle_token=lifecycle_token,
        load_only=load_only,
    )
    with gateway.lock_for(session_id), activity_cm or nullcontext():
        result = gateway.run_turn(ctx, callbacks=callbacks)
        terminal_item_id = resp_gid = anchor_item_id = None
        # Still under the lock: read the just-persisted tail. limit=2 sees
        # [assistant, user] (order=desc) for a simple turn — enough to recover the
        # user anchor for the input_consumed-never-fired fallback in post_event.
        # This is an id-optimization on an already-successful turn, so a read
        # failure degrades to synthetic ids (logged) rather than losing the turn.
        try:
            items = messages_to_items(gateway.transcript(session_id, limit=2, order="desc").rows, order="desc")
        except Exception:  # noqa: BLE001 — never fail an already-succeeded turn over an id read
            logger.warning(
                "post-turn tail read failed for session %s; terminal frame falls back to a synthetic id",
                session_id,
            )
            items = []
        if items:
            # order=desc → items[0] is the newest message row = this turn's terminal
            # assistant message. Derive the response group from the USER anchor's own
            # item (messages_to_items groups every row of the turn under resp_row_<user>),
            # NOT from items[0], so it matches what /items serves. NOTE: limit=2 sees the
            # anchor only for a SIMPLE turn ([assistant, user]); a multi-iteration turn
            # (tool calls) pushes the user row out of the window, so anchor_item_id is
            # None (and resp_gid falls back to the terminal's group). Both fallback fields
            # are only read when the append-ack ALSO failed — rare×rare — and the terminal
            # id (the load-bearing dedupe key) is still correct. The deep fix (a kernel
            # on_output_persisted ack) is out of this adapter-contained scope.
            # Skip a split supervisor-notice item (id `msg_<n>_notice`, also role "user",
            # SOFT-1892): the anchor must be the RESIDUAL user message so the fallback commits
            # the optimistic bubble under the base `msg_<n>`, not the notice id.
            user_item = next(
                (it for it in items if it.data.get("role") == "user" and not it.id.endswith("_notice")), None
            )
            # Select the terminal by TYPE, not by position: the newest row may now project
            # to several items (its `function_call` cards ride alongside its message), so
            # `items[0]` is no longer guaranteed to be the assistant MESSAGE whose id is the
            # live/reload dedupe key. Fall back to items[0] only if no message is in view.
            terminal_item = next(
                (it for it in items if it.type == "message" and it.data.get("role") == "assistant"), items[0]
            )
            terminal_item_id = terminal_item.id
            anchor_item_id = user_item.id if user_item else None
            resp_gid = user_item.response_id if user_item else terminal_item.response_id
    return TurnOutcome(result, terminal_item_id, resp_gid, anchor_item_id)


def streaming_callbacks(
    hub: FramePublisher,
    session_id: str,
    loop: asyncio.AbstractEventLoop,
    text: str,
    *,
    multi_round: bool = False,
    initial_highest_observed_turn_id: int = 0,
) -> tuple[Callbacks, dict]:
    """Build the turn's callbacks + a holder the adapter reads after the turn.

    Returns ``(callbacks, resp_holder)``. The holder carries:

    - ``resp_id`` — the response-group id the turn streams under (``None`` until a
      response is opened, then ``resp_row_<user_rowid>`` or a provisional id).
    - ``bubble_committed`` — whether the user bubble was committed live (so the
      adapter's post-turn fallback knows whether it still must commit it).
    - ``user_row_id`` — the anchor user row's **raw** ``messages.id`` (SOFT-2140 A2), captured
      straight from the ack — ``None`` on the best-effort-ack-skip path (mirrors
      ``bubble_committed``). This is the PRIMARY id for anything keyed on "this turn's user row"
      that isn't itself part of the live SSE lifecycle: it is set at append time, before any tool
      iteration, so unlike a post-turn tail read it is never pushed out of a limited window by a
      multi-iteration turn.
    - ``ensure_open`` — a worker-thread callable that opens a provisional response
      if one isn't open yet (the ActivityBus observer calls it before a tool card so
      the card never carries a null ``response_id``).

    ``post_event`` reads the holder after the turn (thread-join makes the worker
    write visible); the activity observer reads/calls it during the turn.

    Callbacks wired:

    - ``on_input_consumed`` (SOFT-1776) — fired on the WORKER thread once the user
      row is durable, BEFORE the model loop. The FIRST firing (the turn's anchor)
      commits the optimistic user bubble under its **persisted** id (``msg_<rowid>``
      — so a reconnect re-hydration dedupes it, SOFT-1865) and opens the one
      ``response.created`` the deltas stream under (``resp_row_<rowid>``). QUEUE/STEER
      mid-turn folds are a busy-mode follow-up (SOFT-1330), not emitted here.
    - ``on_stream_delta`` — opens a response first if the ack was skipped (see below),
      then streams the text.
    - ``on_status`` — the kernel's phase-announcement channel, published as ``session.phase``
      (``translate.EVT_SESSION_PHASE``). Fires on the WORKER thread (and, for tool-side emitters,
      on the concurrent ``scigent-tool`` pool threads), so it marshals its fenced
      ``publish_if_open`` callback to the loop like every other off-loop publisher here. Payload
      is the fixed contract
      ``{"conversation_id": session_id, "label": <str|None>, "data": <dict>}``: ``conversation_id``
      is REQUIRED (sse.ts drops a frame without it), and the emitter's ``data`` dict is forwarded
      VERBATIM on the wire. The frontend currently stores/renders only ``label`` and drops
      ``data``; retaining it in the event keeps the transport forward-compatible. This rail
      is NOT tied to the response group: a phase can be announced before any response is open
      (that is the whole point — the 2-15s pre-first-token window), so it deliberately does NOT
      call ``ensure_open``. **Clearing:** a phase is transient; ``app.run_one`` clears before the
      terminal status on success/failure, while its ``finally`` is the all-path backstop and owns
      cancellation. A stale phase therefore cannot outlive its turn.

    All four callbacks are individually exception-guarded here, not just at the
    ``Callbacks.<name>()`` dispatch helpers. ``compression.py`` currently guards its own direct
    call, but this boundary must remain safe for any future or test caller that invokes
    ``callbacks.on_status`` directly without that upstream protection.

    **Best-effort-ack safety.** ``on_input_consumed`` is best-effort: on a transient
    append write it's skipped even though the turn succeeds (``agent.py``
    ``_persist_and_ack``). If it never fires, ``response.created`` would otherwise
    only be emitted post-turn — *after* deltas/tool beats already streamed — which
    double-renders the reply (the reducer flushes the orphaned streamed text as its
    own block). So a delta or tool beat lazily opens a provisional response first
    (``ensure_open``); a set-once **lock** keeps exactly one ``response.created`` per
    turn. The lock is required, not decorative: ``on_input_consumed``/``on_stream_delta``
    fire on the single worker thread, but ``ensure_open`` is ALSO called by the activity
    observer from the kernel's *concurrent* ``scigent-tool`` pool threads (parallel tool
    beats, ``agent.py`` ``_invoke_tool``), so two beats could otherwise both see
    ``resp_id is None`` and emit two ``response.created`` frames with different ids.

    Every publish is marshaled via ``session_host.publisher.marshal_to_loop`` (the publisher's queues
    live on ``loop``; the turn runs on a worker thread). Tool progress is NOT emitted
    here — live tool activity flows through the ActivityBus observer
    (``scigent/session_host/activity.py``, SOFT-1831).
    """
    initial_turn_watermark = max(0, initial_highest_observed_turn_id)
    resp_holder: dict = {
        "resp_id": None,
        "bubble_committed": False,
        "user_row_id": None,
        "current_turn_id": None,
        "last_closed_resp_id": None,
        # A fresh resume holder owns only turns after the seeded closed-generation ceiling. Starting
        # both watermarks there prevents its first closed interval from claiming pre-resume turns.
        "last_closed_turn_id": initial_turn_watermark,
        "highest_observed_turn_id": initial_turn_watermark,
        "turn_response_ids": {},
        "closed_turn_intervals": [],
        "released": False,
        "retired_response_id": None,
    }
    # SOFT-3116: every response-generation transition and response-scoped enqueue is serialized here.
    # RLock permits a compound callback (consumed/delta/reasoning) to use the same guarded publisher
    # without weakening the single state owner. Registry code may take its lock then this one; holder
    # callbacks never acquire the registry lock, so the order cannot invert.
    _open_lock = threading.RLock()
    # SOFT-3017: the reasoning rail's state. NOT worker-thread-only — an earlier version of this
    # comment said so and was wrong, which is how a real duplication bug got in. Three threads touch it:
    # the turn worker (`on_thinking`/`on_delta`), the ACTIVITY drain thread (the tool-card boundary calls
    # `close_reasoning`), and the router (`thinking_restart` between retries). `_flush_reasoning`'s
    # join-then-clear is two bytecodes, so unsynchronized it published the same chars twice — the exact
    # corruption this rail's section boundaries exist to prevent — or dropped an append that landed
    # between them. One lock covers the buffer, the section flag, and the teardown fence together,
    # because every operation touches at least two of the three.
    _reasoning_lock = threading.RLock()
    in_reasoning = False
    _phase_lock = threading.Lock()
    phase_closed = False
    thinking_closed = False
    reasoning_published_in_section = False
    reasoning_buf: list[str] = []  # SOFT-3017: coalescing buffer, see _flush_reasoning

    def pub(evt_type: str, data: dict) -> bool:
        # Via marshal_to_loop for the shutdown guard: this is the highest-volume worker-thread
        # publisher (one call per streamed token), so a loop that closes mid-turn used to raise
        # here per delta — swallowed by Callbacks with a bare `pass`, but noisily upstream.
        with _open_lock:
            if resp_holder["released"]:
                return False
            marshal_to_loop(loop, hub.publish, session_id, evt_type, data)
            return True

    def pub_reasoning(evt_type: str, data: dict) -> None:
        """Publish a reasoning frame behind a fence checked ON THE LOOP, not at call time.

        This is what `close_phase` gets right and the first cut of this rail got wrong. Setting a bit
        on the emitter thread does not stop a frame ALREADY queued by `call_soon_threadsafe`: it runs
        after teardown regardless, which is how `[response.completed, response.created,
        reasoning.started, reasoning_text.delta]` was still reachable with a fence in place. Re-checking
        inside the queued callback is the only thing that closes that window.
        """

        def publish_if_open() -> None:
            with _reasoning_lock:
                if thinking_closed:
                    return
                with _open_lock:
                    if resp_holder["released"]:
                        return
                    try:
                        hub.publish(session_id, evt_type, data)
                    except Exception:  # noqa: BLE001 — a reasoning frame must never break the turn
                        logger.debug("reasoning publish failed for session %s", session_id, exc_info=True)

        with _open_lock:
            if resp_holder["released"]:
                return
            marshal_to_loop(loop, publish_if_open)

    def _open_once(candidate: str, publisher: Callable[[str, dict], None] | None = None) -> str | None:
        # Set-once open: the FIRST caller (worker thread OR a concurrent scigent-tool pool
        # thread via the activity observer) wins the lock, sets resp_id, and publishes
        # exactly one response.created; later callers return that same id. Enqueue while holding the
        # holder lock so release cannot retire the callbacks between the authority check and publish.
        with _open_lock:
            if resp_holder["released"]:
                return None
            if resp_holder["resp_id"] is not None:
                return resp_holder["resp_id"]
            resp_holder["resp_id"] = candidate
            (publisher or pub)(EVT_RESPONSE_CREATED, {"response": {"id": candidate}})
            return candidate

    def ensure_open(publisher: Callable[[str, dict], None] | None = None) -> str | None:
        # Ack-skip safety: a delta/tool beat must not stream under no response.
        # Provisional id (the ack that would give us resp_row_<user> was skipped).
        #
        # SOFT-3017: ``publisher`` lets the REASONING rail open its response through its own fenced
        # publisher. Without it the ``response.created`` this mints rode the unfenced ``pub``, so an
        # orphaned worker's first thinking chunk still queued a response AFTER the turn's
        # ``response.completed`` — the reducer renders that as a brand-new turn bubble containing only a
        # thought, and nothing corrects it (reasoning has no terminal item and no ``/items`` projection).
        # Found by the DeferredLoop fixture; every prior test ran the callable inline and was blind to it.
        with _open_lock:
            if resp_holder["released"]:
                return None
            if resp_holder["resp_id"] is not None:
                return resp_holder["resp_id"]
            return _open_once(f"resp_{uuid4().hex}", publisher)

    resp_holder["ensure_open"] = ensure_open

    def close_phase() -> None:
        """Fence this turn's phase publisher before teardown yields to the loop.

        ``on_status`` may run on the turn worker or a concurrent ``scigent-tool`` pool thread. Those
        callers queue work with ``call_soon_threadsafe`` while ``_TurnRunner.run_one`` tears down
        synchronously on the event loop. Without this closed bit, a publish already queued before
        teardown can execute after the clear and terminal status. The queued loop callback checks
        the bit at execution time, so closing before the loop regains control drops both that window
        and any later caller. Its order relative to the synchronous clear itself is immaterial.
        """
        nonlocal phase_closed
        with _phase_lock:
            phase_closed = True

    resp_holder["close_phase"] = close_phase

    def on_consumed(ev: InputConsumed) -> None:
        # Only the anchor (first) user message drives the live lifecycle. Multi-round children also
        # use this durable ack as their authoritative generation -> response binding. Activity may
        # resolve concurrently, so SOFT-3116 moves the complete transition under `_open_lock`.
        #
        # SOFT-3116: opt-in round-boundary handling for a delegated child. `multi_round`
        # is set by `ChildStreams.open()`, which binds ONE callback set at spawn and reuses it
        # across every `run_conversation` call the child ever makes — including completion-review
        # revision rounds and resume. Left as-is, round 2+ silently early-returned here, so no
        # `response.completed` ever closed round 1's group and no `response.created` ever opened
        # round 2's. Consequence: every round's text_delta appended to the (since removed) SSE replay
        # buffer's round-1 turn, and any client that subscribed replayed
        # the whole concatenated transcript as one giant delta under round 1's group — while
        # `/items` projected each round's persisted rows under their own groups, so both rendered
        # and duplicated. Restart cleared it only because the buffer is process-local.
        # HOST path leaves this off: `post_event` binds fresh callbacks per POST, and within one
        # POST the queue-fold seam can fire `on_input_consumed` more than once for the SAME turn
        # (a folded queued row PLUS the seed row), which is NOT a new round — treating it as one
        # would double-publish `session.input.consumed` under this closure's fixed `text`, which
        # `test_a_queued_message_becomes_durable_once_a_turn_folds_it` pins.
        with _open_lock:
            if resp_holder["released"]:
                return
            already_committed = resp_holder["bubble_committed"]
        if multi_round and already_committed:
            close_current_round()
        elif already_committed:
            return

        with _open_lock:
            if resp_holder["released"]:
                return
            turn_id = max(0, ev.turn_id)
            resp_holder["bubble_committed"] = True
            resp_holder["user_row_id"] = ev.item_id
            if turn_id:
                resp_holder["highest_observed_turn_id"] = max(resp_holder["highest_observed_turn_id"], turn_id)
            # Prefer the persisted group id. A genuinely current ack-skip delta/activity may already
            # have opened an unassociated provisional response; this ack claims it rather than
            # creating a second anchor. A recorded generation is immutable for this holder lifetime.
            resp_id = resp_holder["resp_id"]
            opened = resp_id is None
            if opened:
                resp_id = response_group_id(ev.item_id)
                resp_holder["resp_id"] = resp_id
            if turn_id:
                existing = resp_holder["turn_response_ids"].get(turn_id)
                if existing is None:
                    resp_holder["turn_response_ids"][turn_id] = resp_id
                elif existing != resp_id:
                    # A consumed generation can race a late known activity while a later response is
                    # open. Never rewrite the exact map: the stale event keeps its original owner.
                    return
                resp_holder["current_turn_id"] = turn_id
            # Publish only after the generation binding is complete. Immediate-loop subscribers and
            # production event-loop consumers must never observe a created response whose owning turn
            # is still absent from the authoritative map.
            pub(EVT_INPUT_CONSUMED, user_bubble_event(message_item_id(ev.item_id), text))
            if opened:
                pub(EVT_RESPONSE_CREATED, {"response": {"id": resp_id}})

    def _closed_response_for(turn_id: int) -> str | None:
        for start_turn_id, end_turn_id, response_id in reversed(resp_holder["closed_turn_intervals"]):
            if start_turn_id <= turn_id <= end_turn_id:
                return response_id
        return None

    def resolve_activity(turn_id: int) -> str | None:
        """Resolve an ACTIVITY generation without letting a stale beat open or claim a later round."""
        with _open_lock:
            if resp_holder["released"]:
                return None
            if turn_id <= 0:
                return resp_holder["resp_id"]

            known = resp_holder["turn_response_ids"].get(turn_id)
            if known is not None:
                resp_holder["highest_observed_turn_id"] = max(resp_holder["highest_observed_turn_id"], turn_id)
                return known

            highest = resp_holder["highest_observed_turn_id"]
            if turn_id <= highest:
                backdated = _closed_response_for(turn_id)
                if backdated is not None:
                    return backdated
                # No CLOSED round owns this generation, so it is not stale — it belongs to the round
                # still open. Two ordinary shapes land here, and both are cards the user must see:
                #
                # * a tool's terminal beat. `starting` and `done` share ONE generation, and the first
                #   of them raised the watermark to it, so the second arrives at `turn_id == highest`.
                #   Dropping it publishes a card that never settles — a spinner for the rest of the run.
                # * a STRAGGLER from an earlier iteration. `_dispatch_tools_concurrent` abandons a tool
                #   at its dispatch bound and the beat is stamped at EMIT time, so a slow tool's
                #   terminal beat can carry a generation two or more behind the current one.
                #
                # Returning the open response is also what keeps `close_current_round`'s backdating
                # meaningful: once a round really has closed, `_closed_response_for` claims the
                # generation above and this line is never reached for it.
                return resp_holder["resp_id"]

            current_resp_id = resp_holder["resp_id"]
            if current_resp_id is not None:
                # ADOPT the open response, including for a generation NEWER than the one it is
                # bound to. That case is not a new round — it is the ordinary inside-a-round shape:
                # the kernel bumps `_turn_id` once per worker LLM round-trip (`agent.py`, just
                # before `_call_llm(role="worker")`), while `on_input_consumed` fires ONCE, for the
                # round's own user row. So a child's second and every later tool call arrives at a
                # generation the holder has never seen and which is newer than the bound one.
                #
                # This branch used to `return None` there, to stop "a distinct newer generation
                # borrowing an associated response". Measured on a live cluster, that rejected
                # generations 2 through 10 against `current_turn_id=1`, so a delegated child
                # rendered NO live tool cards at all and its steps appeared only on reload.
                #
                # Adoption also moves the live rail TOWARD the durable projection rather than away
                # from it: `/items` groups by user row (`group_ids_by_row`), so a round's tool calls
                # project under that round's `resp_row_<row>` rather than one group per LLM
                # iteration. Not an exact identity — a round carrying a nudge row splits there too,
                # and a woken parked child never re-acks so its cards ride a provisional id `/items`
                # will not project — but strictly closer than a card per generation, or none at all.
                #
                # The two protections that mattered are untouched. A STALE beat (generation at or
                # below the watermark) never reaches here — it is backdated to its closed response
                # above. And a genuine ROUND boundary runs `close_round`, which clears `resp_id`, so
                # the next round finds nothing to adopt and mints its own group below. What remains
                # is a round boundary whose `close_round` did NOT run: its first cards land in the
                # previous group until the next ack re-anchors. That is cosmetic and self-heals on
                # reload, where losing every in-round card did not.
                resp_id = current_resp_id
            else:
                resp_id = _open_once(f"resp_{uuid4().hex}")
                if resp_id is None:
                    return None

            # Deliberately NOT recorded in `turn_response_ids`: that map is the ACK's identity
            # record, and `on_consumed` refuses to rewrite an entry it does not own — by returning
            # early, AFTER installing the new `resp_id` and BEFORE publishing. Claiming generations
            # here therefore made an ack whose generation a beat had already adopted emit
            # `response.completed` and nothing else: no user bubble, no `response.created`, and
            # because the (since removed) SSE replay buffer only buffered after `response.created`, the whole round's
            # streamed text missing from the reconnect replay. Two independent reviews reproduced it.
            #
            # Nothing needs the entry. A repeat beat at this generation resolves through the
            # open-round fall-through above, and `close_current_round` derives its closed interval
            # from `current_turn_id`, which is why that one IS still advanced here.
            resp_holder["current_turn_id"] = turn_id
            resp_holder["highest_observed_turn_id"] = turn_id
            return resp_id

    resp_holder["resolve_activity"] = resolve_activity

    def close_current_round(through_turn_id: int | None = None) -> None:
        """End the CURRENT round's response group on this session's stream, without unregistering.

        Publishes ``response.completed`` for the currently open ``resp_id``, which is what
        a replaying publisher keys on to clear its per-turn buffer, and resets the
        ``bubble_committed`` / ``resp_id`` flags so the NEXT ``on_input_consumed`` can open a
        fresh group anchored on its own user row.

        Symmetric to :func:`close_reasoning` / :func:`close_thinking`, and it composes with them —
        every close-round is also a reasoning-section boundary, so the reasoning tail flushes
        before the terminal frame instead of being stranded past it. No-op when no response is
        open (a delegate that finished its brief without any live streaming, or an idempotent re-call
        from a second chokepoint).

        Called by ``on_consumed`` on a multi-round boundary (the START of round 2+), AND by the
        delegation layer at the END of each ``run_conversation`` for a child via the
        ``close_child_stream_round`` seam — so a delegate that FINISHES a round without a
        following one starting (the park case) still clears its buffer at that moment, rather
        than leaking it until ``release`` fires at the child's terminal chokepoint. Kept on the
        holder rather than as a free function because the closure state (``_open_lock``,
        ``resp_holder``, ``pub``) is what any close-round must touch.
        """
        close_reasoning()
        with _open_lock:
            if resp_holder["released"]:
                return
            watermark = max(0, through_turn_id or 0)
            if resp_holder["resp_id"] is None:
                # Nothing open to close. Return BEFORE raising the watermark: raising it here while
                # recording no interval strands every generation up to it — `_closed_response_for`
                # has nothing to claim them with, and the NEXT round's `interval_start` (derived from
                # `last_closed_turn_id`, which this path also leaves untouched) retroactively files
                # them under that round's response id.
                return
            if watermark:
                resp_holder["highest_observed_turn_id"] = max(resp_holder["highest_observed_turn_id"], watermark)
            prev_resp = resp_holder["resp_id"]
            current_turn_id = resp_holder["current_turn_id"] or 0
            closed_through_turn_id = max(resp_holder["last_closed_turn_id"], current_turn_id, watermark)
            interval_start = resp_holder["last_closed_turn_id"] + 1
            if closed_through_turn_id >= interval_start:
                resp_holder["closed_turn_intervals"].append((interval_start, closed_through_turn_id, prev_resp))
            resp_holder["last_closed_resp_id"] = prev_resp
            resp_holder["last_closed_turn_id"] = closed_through_turn_id
            resp_holder["bubble_committed"] = False
            resp_holder["resp_id"] = None
            resp_holder["current_turn_id"] = None
            pub(
                EVT_RESPONSE_COMPLETED,
                {
                    "response": {
                        "id": prev_resp,
                        "status": "completed",
                        "round_boundary": True,
                    }
                },
            )

    resp_holder["close_current_round"] = close_current_round

    def current_or_last_response_id() -> str | None:
        with _open_lock:
            return resp_holder["resp_id"] or resp_holder["last_closed_resp_id"]

    resp_holder["current_or_last_response_id"] = current_or_last_response_id

    def retire() -> str | None:
        """Revoke every captured callback and return the stable id for the true terminal."""
        with _open_lock:
            if not resp_holder["released"]:
                resp_holder["released"] = True
                resp_holder["retired_response_id"] = resp_holder["resp_id"] or resp_holder["last_closed_resp_id"]
                # Phase labels are holder callbacks too. Fence both a label already queued on the loop
                # and a captured callback invoked after release before the ordinary terminal is enqueued.
                close_phase()
            retired_response_id = resp_holder["retired_response_id"]
        # The hook owns this holder closure; identity-checking prevents a late retirement from
        # clearing the fresh hook installed by an accepted resume.
        hub.set_flush_hook(session_id, None, if_current=_flush_reasoning)
        return retired_response_id

    resp_holder["retire"] = retire

    def on_delta(t: str) -> None:
        ensure_open()
        # SOFT-3017: streamed answer text CLOSES the open reasoning section, mirroring the frontend
        # reducer's own boundary — so the NEXT thought of an interleaved think -> speak -> think turn
        # opens a fresh section instead of appending to a thought the answer already interrupted.
        # Flushes the coalescing buffer FIRST, so the tail of the thought cannot arrive after the
        # answer text it preceded.
        _flush_reasoning()
        nonlocal in_reasoning
        with _reasoning_lock:
            in_reasoning = False
        pub(EVT_TEXT_DELTA, {"delta": t})

    def _flush_reasoning() -> bool:
        """Publish the buffered reasoning chars as ONE delta. No-op when the buffer is empty.

        Every boundary flushes before acting on it — text, a tool card, a retry, AND teardown — so
        coalescing never swallows a thought. Drain and publish happen under one lock: the join and the
        clear are two bytecodes, and two threads reaching them concurrently published the same chars
        twice. The return value tells a reconnect drain whether this is the first published delta in
        the current section, so its new queue can receive an explicit ``reasoning.started`` first.
        """
        nonlocal reasoning_published_in_section
        with _reasoning_lock:
            if not reasoning_buf:
                return False
            needs_started_for_reconnect = not reasoning_published_in_section
            pending = "".join(reasoning_buf)
            reasoning_buf.clear()
            reasoning_published_in_section = True
            pub_reasoning(EVT_REASONING_DELTA, {"delta": pending})
            return needs_started_for_reconnect

    def close_reasoning() -> None:
        """End the open reasoning SECTION, so the next chunk opens a fresh one.

        Exposed on the holder for the two boundaries the frontend reducer already honours and the
        server previously did not, which left the two desynced:

        * a TOOL CARD (published by ``activity.py``; ``blockStream.ts`` closes reasoning on it).
          ``think -> tool -> think`` is the dominant agentic shape, and with only ``on_delta``
          clearing the flag the second thought's delta carried NO ``reasoning.started``. It rendered
          anyway — but only via the reducer's out-of-order implicit-start fallback, so the contract
          this rail advertises ("started once per section") was being honoured by a vendored compat
          path rather than by us.
        * a mid-stream PROVIDER RETRY (``_send_with_transient_retry`` re-calls ``provider.send`` on a
          timeout — exactly the failure mode of a 60-90s thinking stream). Attempt 1's partial
          thinking is already on the wire and attempt 2 re-streams from the top; with the flag still
          set there was no boundary between them and the panel read
          ``I should check the I should check the schema first.`` Text deltas duplicate the same way
          but the terminal message item replaces them — reasoning has no terminal item, so that
          corruption was permanent. A fresh section makes the retry legible instead.
        """
        _flush_reasoning()
        nonlocal in_reasoning, reasoning_published_in_section
        with _reasoning_lock:
            in_reasoning = False
            reasoning_published_in_section = False

    resp_holder["close_reasoning"] = close_reasoning

    def close_thinking() -> None:
        """Fence this turn's reasoning publisher before teardown yields to the loop.

        The exact counterpart of :func:`close_phase`, and needed for the same reason: ``run_one``
        tears down on the event loop while ``anyio.to_thread.run_sync`` leaves the worker thread
        alive, so a client that disconnects mid-turn leaves an orphaned worker still
        streaming thinking. Unfenced, its frames arrived AFTER ``response.completed`` — and on the
        ack-skip path ``ensure_open`` then minted a fresh ``response.created`` after it, which the
        reducer turns into a whole new turn bubble containing nothing but a thinking block. ``/items``
        projects no reasoning, so nothing ever corrected it.
        """
        nonlocal thinking_closed
        with _reasoning_lock:
            # Drain and fence atomically. Calling `_flush_reasoning` here would only ENQUEUE the tail;
            # this synchronous fence would then make that queued callback drop itself on the loop.
            # Any chars appended before this critical section are included. A callback already past
            # its first fence probe can still append after this section, but its queued publisher
            # re-checks `thinking_closed` on the loop and drops; those orphaned chars cannot reach the
            # wire or a reconnect because this turn's hook is cleared below.
            pending = "".join(reasoning_buf)
            reasoning_buf.clear()
            thinking_closed = True
        # `close_thinking` is called by `_TurnRunner.run_one` on the event loop before either terminal
        # response frame. Publish the captured tail directly to preserve that ordering; the hub call is
        # deliberately outside `_reasoning_lock` so fan-out never lengthens the critical section.
        if pending:
            with _open_lock:
                if not resp_holder["released"]:
                    try:
                        hub.publish(session_id, EVT_REASONING_DELTA, {"delta": pending})
                    except Exception:  # noqa: BLE001 — a reasoning frame must never break turn teardown
                        logger.debug("final reasoning publish failed for session %s", session_id, exc_info=True)
        # Identity-checked clear: a late turn-1 teardown must not remove the hook turn 2 installed.
        hub.set_flush_hook(session_id, None, if_current=_flush_reasoning)

    resp_holder["close_thinking"] = close_thinking
    # SOFT-3017: let a NEW subscriber drain the coalescing buffer before it reads the replay, so a
    # reconnect inside the first `_REASONING_FLUSH_CHARS` of a thought is not dead air. Cleared by
    # `close_thinking` so a finished turn's closure can never publish into a later one.
    hub.set_flush_hook(session_id, _flush_reasoning)

    def on_thinking(chunk: str) -> None:
        # SOFT-3017: the extended-thinking rail. Opens the response first for the same reason
        # on_delta does — thinking is the FIRST thing a turn produces (before any token and before
        # any tool beat, which is exactly why its pause is the longest silence on the stream), so on
        # the ack-skip path a reasoning frame would otherwise stream under no response and orphan
        # from the turn's bubble. NOT worker-thread-only: the tool-card boundary calls `close_reasoning` from the ACTIVITY drain
        # thread and `thinking_restart` comes from the router, which is why `_reasoning_lock` guards the
        # state below (see the module-level comment). An earlier version of THIS line claimed otherwise
        # and that claim is how a real duplication bug got in.
        if not chunk:
            # An empty chunk must not open a section: an empty reasoning block renders as a
            # "thinking…" indicator with no content and nothing to close it.
            return
        with _open_lock:
            if resp_holder["released"]:
                return
        # Teardown fence FIRST — before ensure_open, which is the call that would otherwise mint a
        # post-`response.completed` group for an orphaned worker (see close_thinking). The queued-frame
        # window is closed separately, inside `pub_reasoning`.
        with _reasoning_lock:
            if thinking_closed:
                return
        ensure_open(pub_reasoning)
        nonlocal in_reasoning, reasoning_published_in_section
        with _reasoning_lock:
            if not in_reasoning:
                in_reasoning = True
                reasoning_published_in_section = False
                pub_reasoning(EVT_REASONING_STARTED, {})
        # COALESCED, not one frame per provider event (SOFT-3017). Anthropic emits `thinking_delta` at
        # roughly token granularity, so a 79s thinking phase is thousands of frames where this stream
        # previously carried ~5 heartbeats. That matters because `FramePublisher`'s per-subscriber queue is
        # bounded (256) and DROP-OLDEST: a client that stalls its read for a couple of seconds mid-
        # thinking would overflow it, and the frames evicted are the OLDEST — `response.created`,
        # `session.input.consumed`, earlier answer text — not the reasoning that caused the overflow.
        # Silently truncated answers, with no reconnect triggered because bytes keep flowing. Buffering
        # to a char threshold bounds frames per turn to O(thinking chars / _REASONING_FLUSH_CHARS) while
        # staying well under a human's perception of "live" for a rail that is prose, not tokens.
        with _reasoning_lock:
            reasoning_buf.append(chunk)
            over_threshold = sum(len(part) for part in reasoning_buf) >= _REASONING_FLUSH_CHARS
        if over_threshold:
            _flush_reasoning()

    def on_status(label: str, data: dict | None = None) -> None:
        # Phase announcement (kernel `Callbacks.on_status`). Deliberately does NOT ensure_open:
        # the whole value of this rail is the pre-first-token window, before any response exists.
        # Defense at the platform boundary: compression currently guards its direct call, but any
        # future or test caller may invoke `callbacks.on_status(...)` directly rather than through
        # `Callbacks.status()`. A broken subscriber must never break such a caller's turn.
        with _phase_lock:
            if phase_closed:
                return
        phase_event = session_phase_event(session_id, label, data)

        def publish_if_open() -> None:
            # Checked on the event loop when this queued callback actually runs, not on the
            # emitter thread when it is scheduled. That is the fence against a pre-teardown
            # call_soon_threadsafe callback arriving after the turn's clear.
            with _phase_lock:
                if phase_closed:
                    return
                try:
                    hub.publish(session_id, EVT_SESSION_PHASE, phase_event)
                except Exception:  # noqa: BLE001 — a phase label must never break the turn
                    logger.debug("session.phase publish failed for session %s", session_id, exc_info=True)

        marshal_to_loop(loop, publish_if_open)

    def on_iteration_durable(_turn_id: int) -> None:
        # Flush any coalesced reasoning before queuing the boundary. The shared holder lock
        # serializes this enqueue with every text/reasoning publish enqueue, so the event loop
        # records all durable deltas before clearing and every later delta after it.
        _flush_reasoning()
        with _open_lock:
            if resp_holder["released"]:
                return
            response_id = resp_holder["resp_id"]
            if isinstance(response_id, str):
                marshal_to_loop(loop, hub.checkpoint_inflight, session_id, response_id)

    cbs = Callbacks(
        on_stream_delta=on_delta,
        on_input_consumed=on_consumed,
        on_status=on_status,
        on_thinking=on_thinking,
        on_iteration_durable=on_iteration_durable,
        # SOFT-3017: the router fires this before a transient-retry re-stream, so the abandoned
        # partial thought is closed off and the fresh attempt renders as its own section.
        on_thinking_restart=close_reasoning,
    )
    return cbs, resp_holder
