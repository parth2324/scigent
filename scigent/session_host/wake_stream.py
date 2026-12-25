"""WakeStream — live SSE rendering for CHILD and workflow autonomous wakes.

The defect this closes. A background delegation child finishes; ``CHILD_FINISHED`` fires;
``IdleNotify`` publishes one ``session.notification`` and the frontend pops a completion toast
immediately. The actual outcome, though, is narrated by the HOST's resumed wake turn — and that turn
ran under ``Callbacks.noop()`` (``ScigentGateway.inject_child_turn``), so it emitted **zero** SSE frames.
The user saw "background task finished" and then a transcript that sat frozen for however long the
host's LLM turn took, with the narration appearing only on reload. Not latency: no frames existed.

This class is the platform half of :class:`scigent.gateway.runner.WakeStreamHook`. It gives that wake a
real callback set so the host's narration streams into the HOST's own ``/stream``, and closes the
response out with the same ``response.output_item.done`` → ``response.completed`` pair a POST turn
ends on (``app.run_one``) — carrying the PERSISTED row id, so a reload de-dupes the block by id
instead of double-rendering it beside the live one.

Four constraints shape the implementation; each has a silent failure mode.

1. **Wrong thread.** ``begin``/``end`` and every callback run on a gateway delivery thread, never on
   the loop that owns the hub's queues. Every publish therefore goes through
   ``session_host.publisher.marshal_to_loop``, per :class:`~scigent.session_host.publisher.FramePublisher`'s loop-affinity INVARIANT.

2. **The fence must be ON the loop.** Setting a closed bit on the emitter thread cannot stop a
   callback ``call_soon_threadsafe`` has already queued. So the bit is re-checked *inside* the queued
   callable, at execution time on the loop — the same shape ``turns.streaming_callbacks``'
   ``publish_if_open`` uses for the phase rail. Without it, teardown (or a second wake) can land a
   frame after this response was closed out.

3. **One emitter per wake, via ``threading.local``.** ``begin`` is called BEFORE ``run_turn`` takes
   the per-session lock, so N children finishing at once means N delivery threads all inside
   ``begin`` for the SAME parent before any of their turns starts. A dict keyed on session id would
   let wake B's emitter overwrite wake A's mid-stream and orphan A's open response. ``_deliver_child``
   calls ``begin`` and ``end`` on one thread, so thread-local storage keys the emitter by exactly the
   thing that owns it. (``_live`` is a separate registry that exists only so ``close()`` can fence
   emitters belonging to *other* threads.)

4. **No client is the normal case.** A wake fires headless — cron, CLI, a closed tab. Nothing here
   asks who is listening: ``FramePublisher.publish`` into an unsubscribed session is a documented no-op
   returning 0. That is strictly better than gating on a subscriber count, because a tab that
   reconnects mid-wake gets the in-flight-text replay and picks the narration up part-way.

What this does NOT render, stated so nobody assumes otherwise: no ``session.input.consumed`` (a wake
has no user message — the machine block rides in ``fold_prefix``), no ``session.status``
running/idle transitions (the status rail is owned by ``app.run_one``, and a wake overlapping a user
turn would fight it for the resting value), no tool cards (those come from the per-turn ActivityBus
observer, which only ``post_event`` enters), and no ``session.usage``. Text + the response lifecycle
is the smallest thing that fixes the reported symptom.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any
from uuid import uuid4

from scigent.gateway.contract import Gateway
from scigent.kernel.agent import ResultDict
from scigent.kernel.callbacks import Callbacks
from scigent.session_host.frames import (
    EVT_ITEM_DONE,
    EVT_RESPONSE_COMPLETED,
    EVT_RESPONSE_CREATED,
    EVT_TEXT_DELTA,
    content_blocks,
    messages_to_items,
)
from scigent.session_host.publisher import FramePublisher, marshal_to_loop

logger = logging.getLogger(__name__)

# The rails this hook renders. The job rail keeps its hard-coded noop callbacks — see
# ``ScigentGateway.inject_turn``'s SOFT-3071 scope note.
VISIBLE_WAKE_RAILS = frozenset({"child", "workflow"})


class _WakeEmitter:
    """One wake turn's live response group: lazy open, streamed deltas, one terminal close."""

    def __init__(self, *, hub: FramePublisher, loop: asyncio.AbstractEventLoop, session_id: str) -> None:
        self._hub = hub
        self._loop = loop
        self._session_id = session_id
        self._lock = threading.Lock()
        self._resp_id: str | None = None
        self._closed = False

    # --- fenced publish ---------------------------------------------------------------

    def _publish(self, evt_type: str, data: dict[str, Any]) -> None:
        def publish_if_open() -> None:
            # Runs ON the loop. Re-checking here — not at schedule time on the delivery thread — is
            # the whole fence: a frame queued a microsecond before close() must still be dropped.
            with self._lock:
                if self._closed:
                    return
                try:
                    self._hub.publish(self._session_id, evt_type, data)
                except Exception:  # noqa: BLE001 — a frame must never break the wake turn
                    logger.debug("wake %s publish failed for session %s", evt_type, self._session_id, exc_info=True)

        marshal_to_loop(self._loop, publish_if_open)

    def _ensure_open(self) -> str:
        """Open the response group on first output; return its id. Set-once under the lock.

        A provisional id (``resp_wake_<hex>``), not ``resp_row_<user rowid>``: a wake has no user row
        to anchor on. The terminal ``item.done`` still carries the persisted MESSAGE id, which is the
        key the reload path de-dupes on (SOFT-1865) — the group id is not.
        """
        with self._lock:
            if self._resp_id is None:
                self._resp_id = f"resp_wake_{uuid4().hex}"
                fresh = self._resp_id
            else:
                return self._resp_id
        self._publish(EVT_RESPONSE_CREATED, {"response": {"id": fresh}})
        return fresh

    # --- kernel-facing callbacks ------------------------------------------------------

    def callbacks(self) -> Callbacks:
        def on_delta(text: str) -> None:
            self._ensure_open()
            self._publish(EVT_TEXT_DELTA, {"delta": text})

        return Callbacks(on_stream_delta=on_delta)

    # --- lifecycle --------------------------------------------------------------------

    @property
    def streamed_any(self) -> bool:
        """Whether anything has already been published for this wake.

        A response is minted lazily on the first frame, so an open response id is exactly the signal
        "the user has seen something". Used to decide that a zero-iteration wake is junk to suppress
        rather than narration to close out.
        """
        with self._lock:
            return self._resp_id is not None

    def finish(self, *, terminal_item_id: str | None, text: str) -> None:
        """Close the response out: ``item.done`` then ``response.completed``.

        Emits nothing at all when the turn produced neither a streamed delta nor final text — a wake
        that ended empty (or never ran) must not flash an empty bubble. But it DOES open a response
        here if ``text`` is non-empty and nothing streamed: a non-streaming worker backend gives no
        deltas at all, and the narration should still land live rather than only on reload.
        """
        if self._resp_id is None and not text:
            return
        resp_id = self._ensure_open()
        self._publish(
            EVT_ITEM_DONE,
            {
                "item": {
                    "type": "message",
                    # Falling back to a synthetic id costs a duplicated block on the NEXT reload
                    # (nothing to de-dupe against), which is strictly better than dropping the
                    # narration the user just watched stream in.
                    "id": terminal_item_id or f"msg_live_{uuid4().hex}",
                    "response_id": resp_id,
                    "content": content_blocks("assistant", text),
                }
            },
        )
        self._publish(EVT_RESPONSE_COMPLETED, {"response": {"id": resp_id}})
        # The terminal frame already clears a replaying publisher's in-flight buffer; this
        # is the backstop for the path where the terminal frame was never published (fenced-off
        # emitter, closed loop), which would otherwise leave a partial to resurrect as a phantom
        # bubble on a later reconnect.
        marshal_to_loop(self._loop, self._hub.end_inflight, self._session_id)

    def close(self) -> None:
        """Fence this emitter: every frame still queued on the loop becomes a no-op when it runs."""
        with self._lock:
            self._closed = True


class WakeStream:
    """:class:`scigent.gateway.runner.WakeStreamHook` implementation for the web platform.

    Installed by ``SessionHost.start()`` via ``gateway.set_wake_stream_hook(self)`` and cleared
    (plus ``close()``) at teardown. Never raises out of ``begin``/``end`` — the gateway guards both
    anyway, but a hook that throws once per wake would spray the log.
    """

    def __init__(self, *, hub: FramePublisher, loop: asyncio.AbstractEventLoop, gateway: Gateway) -> None:
        self._hub = hub
        self._loop = loop
        self._gateway = gateway
        self._local = threading.local()
        self._lock = threading.Lock()
        # Emitters currently mid-wake, so ``close()`` can fence the ones owned by OTHER threads.
        self._live: set[_WakeEmitter] = set()
        self._closed = threading.Event()

    # --- WakeStreamHook ---------------------------------------------------------------

    def begin(self, session_id: str, rail: str) -> Callbacks | None:
        """Return the callbacks this wake turn streams under, or ``None`` to keep the gateway's noop."""
        if rail not in VISIBLE_WAKE_RAILS:
            return None
        emitter = _WakeEmitter(hub=self._hub, loop=self._loop, session_id=session_id)
        # Thread-local, NOT keyed on session — see constraint 3 in the module docstring.
        self._local.emitter = emitter
        with self._lock:
            # The closed-check lives INSIDE the lock `close()` also takes. Read outside it, a thread
            # could pass the check, have `close()` run to completion, and then register into an
            # already-cleared `_live` — an emitter nothing will ever fence, contradicting the
            # teardown ordering SessionHost.close documents. Small blast radius (`marshal_to_loop` still guards
            # a closed loop), but the stated invariant should actually hold.
            if self._closed.is_set():
                return None
            self._live.add(emitter)
        return emitter.callbacks()

    def end(self, session_id: str, rail: str, result: ResultDict | None) -> None:
        """Close this thread's wake response out. A no-op when ``begin`` never ran for it.

        That case is normal, not defensive: ``_deliver_child`` calls ``end`` unconditionally, while
        ``inject_child_turn`` returns early — before ``begin`` — when another delivery thread already
        drained the queue. No emitter means no open response, so there is nothing to close.
        """
        emitter: _WakeEmitter | None = getattr(self._local, "emitter", None)
        if emitter is None:
            return
        self._local.emitter = None
        try:
            text = result.text if result is not None else ""
            # A wake that did no work must not paint a bubble. `_on_child_finished` spawns a thread
            # per event, and `inject_child_turn` checks the pending queue BEFORE taking the session
            # lock but pops it after — so when two children finish close together (or one finishes
            # while a user turn holds the lock, which widens the window to that whole turn), the
            # losing thread reaches `run_conversation("", fold_prefix="")`. The kernel short-circuits
            # that to the sentinel `(empty input)` with `iterations_used == 0` — a NON-empty string,
            # so the `not text` guard in `finish` lets it through and the host's transcript gets a
            # complete assistant bubble reading "(empty input)".
            #
            # That junk turn predates this rail; it was simply invisible under noop callbacks. Making
            # the wake visible is exactly what would have shipped it to users, so it is suppressed
            # here: no iterations means nothing happened, whatever string the kernel chose to say so.
            if rail == "child" and result is not None and result.iterations_used == 0 and not emitter.streamed_any:
                text = ""
            # Tail read on THIS (delivery) thread, deliberately off the loop. Best-effort, and
            # racier than ``run_turn_blocking``'s equivalent, which reads while still holding the
            # session lock: by here the wake has released it, so a user turn could in principle
            # append first and hand us its row id. Accepted for now — the cost is one reload-time
            # duplicate, and reading under the lock would mean moving this hop inside ``run_turn``.
            emitter.finish(terminal_item_id=self._terminal_item_id(session_id), text=text)
        except Exception:  # noqa: BLE001 — never perturb the delivery worker
            logger.exception("wake-stream close failed for session=%s rail=%s", session_id, rail)
        # Deliberately NOT ``emitter.close()`` here. ``finish`` has just *queued* the terminal frames
        # on the loop; the fence is evaluated when those callbacks run, so flipping the bit now would
        # drop the very frames that close the response and leave the client in perpetual "typing".
        # Nothing publishes on this emitter again — it is off ``_live`` and off the thread-local — so
        # the only fence it still needs is teardown's. It therefore leaves ``_live`` only AFTER
        # ``finish`` returns, so a ``close()`` on another thread that overlaps this close-out can
        # still fence the frames it just queued; deregistering first would let them sail past.
        with self._lock:
            self._live.discard(emitter)

    # --- internals --------------------------------------------------------------------

    def _terminal_item_id(self, session_id: str) -> str | None:
        """The persisted id of the wake's terminal assistant message, or None if unreadable."""
        try:
            items = messages_to_items(self._gateway.transcript(session_id, limit=2, order="desc").rows, order="desc")
        except Exception:  # noqa: BLE001 — an id read must never fail an already-succeeded wake
            logger.warning("wake tail read failed for session %s; terminal frame uses a synthetic id", session_id)
            return None
        terminal = next((it for it in items if it.type == "message" and it.data.get("role") == "assistant"), None)
        return terminal.id if terminal is not None else None

    def close(self) -> None:
        """Refuse new wakes and fence every in-flight one. Called by ``SessionHost.close()`` BEFORE
        ``gateway.set_wake_stream_hook(None)``, for the reason ``IdleNotify.close()`` gives: a
        delivery thread already past the hook lookup runs to completion, and its queued frames must
        become no-ops before the host's loop stops."""
        self._closed.set()
        with self._lock:
            live = list(self._live)
            self._live.clear()
        for emitter in live:
            emitter.close()
