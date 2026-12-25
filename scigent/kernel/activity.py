"""Activity subscription seam: live tool_progress fan-out via the ACTIVITY topic (SOFT-1715, SOFT-1898, SOFT-1906).

Agents emit ``ActivityEvent`` beats to :data:`ACTIVITY` on each tool-progress edge. External observers
subscribe to the topic — sync for fast in-memory handlers (see :class:`LiveSpanIndex`), or
``async_=True`` for slow handlers that may block (see ``scigent/session_host/activity.py``'s SSE
observer). ``Topic.publish`` fans out to sync subs inline and enqueues for async subs on the drain
thread — the emitting agent's tool hot path is never stalled by a slow subscriber.

Before SOFT-1906 this module also exposed an ``ActivityBus`` compat class + ``activity_bus``
singleton with the old ``register``/``deregister``/``emit`` shape and SOFT-1838's own drain-thread
machinery. Both were removed once every caller migrated to ``ACTIVITY.subscribe`` /
``.publish`` — the topic is the only public seam, and its ``async_=True`` opt-in carries the
isolation guarantee.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from itertools import count
from typing import Any

from scigent.pubsub import Topic, registry

logger = logging.getLogger(__name__)

# ---- Beat body caps (SOFT-1857) — unchanged from pre-ps6 ----

_MAX_BEAT_BODY_CHARS = 16_000


def truncate_beat_body(body: str, limit: int = _MAX_BEAT_BODY_CHARS) -> str:
    """Cap a beat's result preview (plain text), appending a marker so the user sees it was truncated."""
    if len(body) <= limit:
        return body
    return f"{body[:limit]}\n… (truncated, {len(body)} chars total)"


def bounded_args_json(args: dict[str, Any] | None, limit: int = _MAX_BEAT_BODY_CHARS) -> str:
    """Serialize tool args to a bounded, ALWAYS-VALID JSON string (SOFT-1857)."""
    if not args:
        return "{}"
    try:
        serialized = json.dumps(args, default=str)
    except (TypeError, ValueError):
        return json.dumps({"_unserializable": "arguments could not be serialized"})
    if len(serialized) <= limit:
        return serialized
    return json.dumps({"_truncated": f"arguments too large ({len(serialized)} chars)"})


# ---- Payload + topic (unchanged from ps0) ----


@dataclass(frozen=True)
class ActivityEvent:
    """One live tool_progress beat from an emitting agent (frozen; code-shape rule 4).

    See the pre-SOFT-1906 docstring in git history for the full field documentation. The field ORDER
    of everything up to ``result`` is kept byte-identical to prior versions; ``call_id`` (SOFT-2825)
    was appended LAST with a default so positional construction at existing call sites is unchanged.

    ``turn_id`` (SOFT-2842 staleness fix) is the emitting agent's ``_turn_id`` at the instant of the
    beat — the TURN IDENTITY that makes a leaked open call DECIDABLE rather than assumed-absent. The
    index stamps it on each :class:`OpenToolCall` and tracks the session's highest observed turn, so a
    consumer can tell "open, in the turn running right now" from "left behind by an earlier turn"
    (see :meth:`LiveSpanIndex.current_turn` and the web mapper's ``current_turn`` filter). ``0`` for
    the emit sites with no turn of their own (the worker positional tap, the synthetic reviewer beat) —
    a session that has NEVER reported a real turn is never judged stale.

    ``call_id`` (SOFT-2825) is the tool call's REAL id — the same ``tool_use.id`` /
    ``tool_result.tool_use_id`` the transcript persists for this call. It is the join key that lets a
    LIVE tool card and its REHYDRATED twin (rebuilt from the persisted blocks on reload) share one
    identity instead of the live card carrying a per-process random id. ``""`` when the emit site has
    no real id (the claude_code worker progress tap, the synthetic reviewer beat) — consumers must
    fall back (see ``scigent/session_host/activity.py::translate_beat``).
    """

    session_id: str
    agent_id: str
    tool_name: str
    status: str
    parent_session_id: str | None = None
    trace_id: str = ""
    span_id: str = ""
    parent_span_id: str | None = None
    args: str | None = None  # SOFT-1857
    result: str | None = None  # SOFT-1857
    call_id: str = ""  # SOFT-2825 — real tool_use id; keep LAST (trailing defaulted field)
    turn_id: int = 0  # SOFT-2842 — the emitting agent's turn identity; see below


ACTIVITY: Topic[ActivityEvent] = registry.topic("evt.activity", ActivityEvent)


# ---- Emitter type: a callable that receives an ActivityEvent ----

ActivityEmitter = Callable[[ActivityEvent], None]
"""Anything the emitting agent can hand a beat to.

``ACTIVITY.publish`` is the real emitter (fans out to sync + async subs). ``NOOP_EMITTER`` below is
the disabled-observer path. Emit call sites invoke the emitter directly: ``self._activity_emitter(evt)``.
"""


def _noop_emitter(event: ActivityEvent) -> None:
    """No-op emitter for the disabled-observer path — emit call sites stay unconditional."""


NOOP_EMITTER: ActivityEmitter = _noop_emitter


# ---- Live span index (SOFT-1709) — sync subscriber on ACTIVITY ----


@dataclass(frozen=True)
class OpenToolCall:
    """One tool call that is OPEN right now (a ``starting`` beat with no terminal beat yet).

    Carries everything a web tool card needs, so a COLD MOUNT mid-turn (full reload, new tab,
    another device) can hydrate the running step from :class:`LiveSpanIndex` instead of seeing
    nothing until the call finishes (SOFT-2842 "Fix B"). No ``tool_result`` row exists for an
    open call and the publisher replays no tool frames, so this in-memory index is the ONLY source
    for that window. (Its cold-mount consumer was the removed web snapshot route; it is kept for a
    Qt cold-mount card, docs/WEB_REMOVAL.md s8.)

    ``call_id`` (the real ``tool_use.id``) and ``span_id`` (the obs span id) are BOTH kept because
    the live SSE card key is decided by their precedence in
    ``scigent/session_host/activity.py::live_card_key`` — a hydrated card must resolve to the SAME
    key the live tail will use for the completion frame, or the user gets two cards. This dataclass
    deliberately does NOT resolve them itself: ``live_card_key`` is the single owner of that
    precedence, so the live and hydration paths can never drift. Either id may be ``""`` — that
    combination is not hydratable (the live key would be the web correlator's per-observer synthetic
    id, which a cold client never saw), and the web mapper drops such an entry.

    ``started_at`` is a wall-clock epoch stamped ON RECEIPT of the ``starting`` beat (the beat
    itself carries no timestamp).

    ``turn_id`` is the OWNING TURN (``ActivityEvent.turn_id``), so a consumer can decide whether this
    entry belongs to the turn running right now or was LEAKED by an earlier one. Trailing default
    ``0`` = "no turn reported" (worker tap / synthetic reviewer beat), which is never judged stale.

    ``parent_session_id`` is the beat's ``ActivityEvent.parent_session_id`` — the HOST that DELEGATED
    to the emitter (obs3/SOFT-1708 sets it). The card itself renders in the CHILD's own transcript
    (SOFT-3017); the host id is what makes that renderable at all on a COLD MOUNT, because a delegate
    runs inside the host's turn and so the host is where the liveness verdict and the response group
    come from (the removed web snapshot's child branch). ``None`` for a session's own beats.
    """

    call_id: str
    span_id: str
    tool_name: str
    args: str | None
    agent_id: str
    started_at: float
    turn_id: int = 0
    parent_session_id: str | None = None


class LiveSpanIndex:
    """Per-session OPEN tool calls, derived from ACTIVITY beats. Sync subscriber (SOFT-1906).

    Handler is a microsecond-fast in-memory mutation under a lock — safe to run inline on the
    publisher's thread. State is instantly consistent after ``ACTIVITY.publish`` returns; tests do
    NOT need to call ``ACTIVITY.join()`` before reading ``current(sid)``.

    Two read models over one store:

    * :meth:`current` / :meth:`snapshot` — the ORIGINAL string API (session → tool name), kept
      byte-compatible for ``gateway.live_activity`` / ``session_activity`` (the Agents panel's self
      row ``current_span``) and the doctor snapshot. ``current`` returns ``None`` between tools and,
      with several calls open, the MOST RECENTLY started one's name.
    * :meth:`open_calls` — the richer per-session list of :class:`OpenToolCall`, in start order.
      Feeds ``session_host.activity.active_tool_calls`` (no production caller since the web
      snapshot route was removed; kept for a Qt cold-mount card, docs/WEB_REMOVAL.md s8).

    CONCURRENCY FIX (SOFT-2842): the store used to be ``dict[session_id, tool_name]``, so a second
    ``starting`` in one session CLOBBERED the first and the first ``done`` cleared the marker for a
    still-running sibling. Parallel tool dispatch (``_dispatch_tools_concurrent``) makes that a real
    loss, not a theoretical one. Open calls are now keyed individually, so concurrent calls — even
    of the SAME tool name — stay distinct and a terminal beat closes only its own call.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # session_id -> {key: OpenToolCall}, insertion-ordered (start order).
        self._open: dict[str, dict[str, OpenToolCall]] = {}
        # session_id -> highest turn_id this session has reported (via a beat or begin_turn). The
        # staleness reference: an open call stamped with an OLDER turn was leaked, not live. Absent =
        # the session never reported a real turn, so nothing about it is decidable → never stale.
        self._turn: dict[str, int] = {}
        self._anon_seq = count()
        ACTIVITY.subscribe(self._on_event)  # sync — microsecond-fast handler

    # ---- ingest ----

    def _on_event(self, event: ActivityEvent) -> None:
        with self._lock:
            if event.status == "starting":
                self._start(event)
            elif event.status in ("done", "error"):
                self._end(event)
            # Unknown/future status is a deliberate no-op.

    def _start(self, event: ActivityEvent) -> None:
        key = event.call_id or event.span_id
        if not key:
            # No transcript id AND no obs span id (worker progress tap, request_tool's escalated
            # inner invoke, synthetic reviewer beats with telemetry off). Mint a UNIQUE local key so
            # concurrent same-name calls still stay distinct in the index — but the entry carries no
            # card key, so the web layer won't hydrate it (see OpenToolCall.card_key).
            key = f"_anon:{event.tool_name}:{next(self._anon_seq)}"
        if event.turn_id:
            # Monotonic by construction (``ScigentAgent._turn_id`` only advances), but take the max
            # anyway so an out-of-order beat can never rewind the reference and mass-stale live calls.
            self._turn[event.session_id] = max(self._turn.get(event.session_id, 0), event.turn_id)
        self._open.setdefault(event.session_id, {})[key] = OpenToolCall(
            call_id=event.call_id,
            span_id=event.span_id,
            tool_name=event.tool_name,
            args=event.args,
            agent_id=event.agent_id,
            started_at=time.time(),
            turn_id=event.turn_id,
            parent_session_id=event.parent_session_id,
        )

    def _end(self, event: ActivityEvent) -> None:
        calls = self._open.get(event.session_id)
        if not calls:
            return
        key = event.call_id or event.span_id
        if key:
            calls.pop(key, None)
        else:
            # Anonymous terminal beat: close the OLDEST open anonymous call of this tool name
            # (FIFO), the same best-effort stance the web ``_CallIdCorrelator`` takes for the
            # identical emit sites. Exact for sequential calls, best-effort under parallelism.
            for k, call in calls.items():
                if k.startswith("_anon:") and call.tool_name == event.tool_name:
                    del calls[k]
                    break
        if not calls:
            self._open.pop(event.session_id, None)

    # ---- turn boundary (SOFT-2842 staleness fix) ----

    def begin_turn(self, session_id: str, turn_id: int) -> None:
        """A new turn is starting for this session: PRUNE whatever is still open, then latch the turn.

        Second line of defense behind the ``turn_id`` stamp. A terminal beat can genuinely never
        arrive — a tool abandoned by ``_dispatch_tools_concurrent``'s dispatch bound keeps running on
        its own thread (an arbitrary Python callable cannot be cancelled, SOFT-1368) and a wedged one
        never returns, so its ``starting`` has no ``done``; a turn torn down by a ``BaseException``
        leaves its open calls behind too. Pruning HERE bounds any such leak to a single turn instead of
        letting it accumulate for the process lifetime, which is what turned one leak into a PERMANENT
        spinner on every later turn (each later turn re-stamped the orphan ``in_progress``).

        Called from ``ScigentAgent.run_conversation`` right after its ``_turn_id`` bump.
        """
        with self._lock:
            self._open.pop(session_id, None)
            self._turn[session_id] = max(self._turn.get(session_id, 0), turn_id)

    def current_turn(self, session_id: str) -> int | None:
        """The highest turn this session has reported, or ``None`` if it never reported one.

        The staleness reference for :func:`scigent.session_host.activity.active_tool_calls`: an open call
        whose ``turn_id`` is older belongs to a turn that is over, so it must be DROPPED rather than
        re-stamped ``in_progress`` (a spinner that can never resolve) or ``failed`` (a spurious red X on
        an idle reload). ``None`` disables the judgement entirely — with no reference we keep everything,
        which is the pre-fix behavior for the emit sites that carry no turn.
        """
        with self._lock:
            return self._turn.get(session_id)

    # ---- reads ----

    def open_calls(self, session_id: str) -> list[OpenToolCall]:
        """This session's currently-open tool calls, in start order (empty when idle/between tools)."""
        with self._lock:
            return list(self._open.get(session_id, {}).values())

    def child_sessions_for_parent(self, parent_session_id: str) -> list[str]:
        """Sessions with OPEN calls that name ``parent_session_id`` as their parent (delegated children).

        Returns the child SESSION ids (never the host itself, even if a beat somehow self-parented) in
        first-seen order. This was the web cold mount's fold-in of child cards into the HOST's snapshot
        until SOFT-3017 moved those cards to the child's own transcript — the host-side read is gone,
        and what remains is the leak oracle: "does this host still have children holding open calls?",
        which is exactly what the SOFT-2826 teardown-reaping tests assert on.
        """
        with self._lock:
            return [
                sid
                for sid, calls in self._open.items()
                if sid != parent_session_id and any(c.parent_session_id == parent_session_id for c in calls.values())
            ]

    def current(self, session_id: str) -> str | None:
        """The session's live tool name — the MOST RECENTLY started open call, ``None`` when none.

        Legacy string API; see the class docstring. Pre-SOFT-2842 this was last-writer-wins over a
        single slot, so an early sibling's ``done`` returned ``None`` while others still ran; it now
        falls back to the remaining open call, which is strictly more accurate for the same shape.
        """
        with self._lock:
            calls = self._open.get(session_id)
            if not calls:
                return None
            return next(reversed(calls.values())).tool_name

    def discard(self, session_id: str) -> None:
        """Drop everything known about a session (teardown: close/evict/interrupt). Idempotent."""
        with self._lock:
            self._open.pop(session_id, None)
            self._turn.pop(session_id, None)

    def snapshot(self) -> dict[str, str]:
        """Legacy fleet read: session id → live tool name, one entry per session with an open call."""
        with self._lock:
            return {sid: next(reversed(calls.values())).tool_name for sid, calls in self._open.items() if calls}

    def reset(self) -> None:
        with self._lock:
            self._open.clear()
            self._turn.clear()


live_span_index = LiveSpanIndex()


def _reset_singleton_for_tests() -> None:
    """Test-isolation hatch (SOFT-1715 acceptance name).

    Clears ACTIVITY's subscriber list (both sync and async), tears down its drain thread if any,
    swaps in a fresh queue. ``live_span_index`` is derived instrument state and must survive the
    reset — we drop its per-session state and re-register its handler on the fresh topic.
    """
    ACTIVITY._reset_for_tests()
    live_span_index.reset()
    ACTIVITY.subscribe(live_span_index._on_event)  # sync re-subscribe
