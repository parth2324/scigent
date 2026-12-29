"""Bridge the kernel's ACTIVITY topic to the session host's FramePublisher (SOFT-1831; the Qt sink).

The kernel emits a live ``ActivityEvent`` per tool invocation — ``"starting"``
before the call and ``"done"``/``"error"`` after (``kernel/agent.py``
``_invoke_tool``), plus, since SOFT-3070, the same pair for a gate-DENIED call,
which never reaches ``_invoke_tool`` at all (``_emit_denial_beats``) and so used
to reach the user only as a red X on the next reload. This module translates
those beats into the
``function_call`` / ``function_call_output`` frames the desktop transcript
(``platforms/qt/core/wire.py``) renders as a live tool card (spinner on start, flips to done when the paired
output arrives).

Card identity (SOFT-2825): the beat now carries the tool call's REAL ``call_id``
— the ``tool_use.id`` the transcript persists — so a live card and the card
rehydrated from the persisted blocks on reload key on the SAME id. The older
``span_id`` (obs) and ``_CallIdCorrelator`` paths remain as fallbacks for emit
sites that have no real id (worker progress tap, synthetic reviewer beat).

Stream routing (SOFT-3017): a beat's card goes to the transcript of the session
that EMITTED it, for the two hops this observer can see — its own session and a
DIRECT delegated child of it. The child's beat streams on the CHILD's own channel,
under the child's own response group (resolved by the injected :data:`ChildGroupResolver`), not the
host's, which is where it used to land: one flat step list mixing two agents' work,
while a client watching the child saw nothing but heartbeats for the whole
delegation. The host keeps its own ``delegate_task`` card (the link between the two
transcripts) and keeps receiving the Agents-panel row deltas for its children.

Delivery ordering (SOFT-3154): the host's OWN card is published by a SYNC subscriber, inline on the
thread that emitted the beat, so it shares the ``call_soon_threadsafe`` rail with the text deltas
instead of taking an extra hop through ACTIVITY's shared drain thread. Only the Agents-panel row
delta still pays that hop. See :func:`activity_observer`.

The guarantee is a HAPPENS-BEFORE edge, not "the same thread" — beats are emitted from ``scigent-tool``
pool threads (SOFT-2795 removed the single-call inline path), and what orders them against the
worker's deltas is ``ex.submit`` … ``future.result()``. So it holds for every tool the worker
COLLECTS, and not for an ABANDONED one: when ``_dispatch_tools_concurrent`` hits its per-future
bound or an interrupt it calls ``ex.shutdown(wait=False, cancel_futures=True)`` and moves on, so a
tool still running has no edge to the deltas that follow and its late beat can still land out of
order. It cannot publish under a RETIRED turn (the ``released`` fence below), but within a live turn
that residual is real and is not what this fix addresses.

Depth is a KNOWN LIMIT, not a claim: a beat carries only its IMMEDIATE parent
(``kernel/agent.py`` sets ``parent_session_id`` from ``self.parent_session_id``),
and no observer is registered for a delegated session's own run, so a GRANDCHILD's
cards reach no stream at all. That was equally true before this change — the host's
filter never matched them either — so it is an unfixed gap rather than a regression,
and closing it needs a parent CHAIN on the beat (or a per-child observer), both
outside this change.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections import defaultdict, deque
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

from scigent.kernel.activity import ACTIVITY, ActivityEvent, OpenToolCall
from scigent.platforms.internal_tools import is_internal_mechanism_tool
from scigent.session_host.frames import (
    EVT_CHILD_SESSION_UPDATED,
    EVT_ITEM_DONE,
    content_blocks,
    hidden_call_notice,
)
from scigent.session_host.publisher import FramePublisher, marshal_to_loop

# The marker shown as a tool's output when it errored. The beat carries no
# message, and the frontend derives a red-X only from *turn-level* failure
# (renderItems.ts), so a per-tool error shows as done-with-this-marker.
_ERROR_OUTPUT = "⚠ tool error"

# SOFT-3070: the tool name both reviewers emit their beats under (``kernel/agent.py::_run_reviewer``
# for the entry gate, ``review/completion_cycle.py`` for the delegated-completion cycle). The review
# is an INTERNAL governance step, not work the user asked for, so it renders NO web card — see
# :func:`translate_beat` and :func:`active_tool_calls`.
REVIEW_TOOL_NAME = "reviewing"


class _CallIdCorrelator:
    """Last-resort call_id pairing: neither a real ``call_id`` nor an obs span id.

    SOFT-2825 put ``ActivityEvent.call_id`` (the real ``tool_use.id``) ahead of both
    rungs below, so this correlator is now the THIRD choice — reached only when the
    emit site has no transcript id (worker progress tap, synthetic reviewer beat)
    AND telemetry is off.

    The frontend reducer keys tool cards by ``call_id``. When a telemetry sink is
    registered, ``ActivityEvent.span_id`` (obs1/obs3) IS that id — shared by the
    tool's ``starting`` and ``done`` beats — and this correlator is bypassed
    entirely. But ``span_id`` is ``""`` when no sink is active (``new_call_id``
    mints ids only when a sink will consume them), so with telemetry off we
    synthesize one here: mint on ``start``, hand the same one back on ``end``
    (FIFO per ``tool_name``). Exact for sequential tools; best-effort under
    parallel same-name tools (each start opens a card; each end closes the oldest
    open one) — the same best-effort stance as ``LiveSpanIndex``. The obs
    ``span_id`` path is exact even under parallelism.

    Thread-safe: on the parallel tool path, ``start``/``end`` are called from
    multiple worker threads.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._open: dict[str, deque[str]] = defaultdict(deque)

    def start(self, tool_name: str) -> str:
        call_id = f"web_tool_{uuid4().hex}"
        with self._lock:
            self._open[tool_name].append(call_id)
        return call_id

    def end(self, tool_name: str) -> str | None:
        with self._lock:
            dq = self._open.get(tool_name)
            if not dq:
                return None
            return dq.popleft()


def belongs_to_host_transcript(event: ActivityEvent, host_session_id: str) -> bool:
    """Does this beat's card render in ``host_session_id``'s OWN transcript?

    True for the host's own beats, and — for ROUTING purposes — for the REVIEWER's (SOFT-2705): its
    beat carries a SYNTHETIC per-review span id as ``session_id`` with the host as parent, but there
    is no ``sessions`` row and therefore no stream a client could ever open, so if it belongs
    anywhere it belongs here. It no longer produces a card either way: ``translate_beat`` drops
    reviewer beats outright (SOFT-3070), so this arm decides only that the beat is not misrouted to
    a child's stream. Anything else with a parent is a real delegated child, whose cards its OWN
    stream carries (``session_host/child_stream.py``) for as long as the CHILD lives — which a
    per-turn observer cannot do, since a backgrounded delegation outlives the host's turn.
    """
    if event.session_id == host_session_id:
        return True
    return event.parent_session_id == host_session_id and event.agent_id == "reviewer"


logger = logging.getLogger(__name__)

_CARD_TRACE_ENV = "SCIGENT_CARD_TRACE"
#: The pre-2026-12-22 name, still honoured so an armed shell keeps working.
_LEGACY_CARD_TRACE_ENV = "SCIGENT_WEB_CARD_TRACE"


def card_trace_enabled(session_id: str) -> bool:
    """Is the opt-in tool-card drop trace switched on for THIS session?

    ``SCIGENT_CARD_TRACE`` (legacy ``SCIGENT_WEB_CARD_TRACE``) takes a session id, and ``1``/``all`` to trace every session. Scoping
    matters more than it looks: ``_observe_card`` is a SYNC subscriber running inline on the
    emitting agent's thread with one observer per live turn, and the unregistered-child gate sees
    every beat in the process while holding ``ChildStreams._lock`` — so a boolean switch makes
    debugging one child cost every agent thread a blocking stderr write per beat (measured ~4 us
    and ~140 bytes per call, against ~0.4 us when off). A session id keeps the cost on the one
    child you are actually chasing.

    Read per call rather than cached at import: a diagnostic you have to restart the daemon to
    *arm* is one you turn on only after you have already lost the run you wanted to see.
    """
    want = (os.environ.get(_CARD_TRACE_ENV) or os.environ.get(_LEGACY_CARD_TRACE_ENV, "")).strip()
    if not want or want.lower() in ("0", "false", "no"):
        return False
    return want.lower() in ("1", "all", "true", "yes") or want == session_id


def trace_card_drop(rail: str, gate: str, event: ActivityEvent, **fields: object) -> None:
    """Record that a tool card was discarded, naming the GATE that discarded it.

    Every publisher of a tool card has several silent ``return``s, and from the outside they are
    indistinguishable: the step simply never appears, then shows up on reload because ``/items``
    projects the persisted ``function_call`` row regardless. This turns "cards are missing" into
    "gate X rejected turn 5 against current 4" in one run.

    Opt-in via ``SCIGENT_CARD_TRACE`` because two of the gates cannot be logged unconditionally:
    the unregistered-session exit sees every beat in the process (host beats included, by design),
    and a frameless beat is routine for reviewer/unmatched-end beats. Both would be noise in normal
    operation and are exactly what you need when a card has gone missing.

    ``fields`` carries only identifiers and generation numbers. Never pass ``event.args`` or
    ``event.result`` through it — those carry user data, and this rail writes to stderr.

    WARNING level when enabled, not ``debug``: SCIGENT installs no logging handlers, so ``debug``
    records reach nobody in any real deployment (``logging.lastResort`` is WARNING) — the same
    reasoning ``idle_notify`` and ``child_stream`` already apply to their own diagnostics.
    """
    if not card_trace_enabled(event.session_id):
        return
    extra = " ".join(f"{k}={v!r}" for k, v in fields.items())
    logger.warning(
        "card-trace[%s] dropped at %s: session=%s tool=%s call_id=%s status=%s turn_id=%s%s",
        rail,
        gate,
        event.session_id,
        event.tool_name,
        event.call_id,
        event.status,
        event.turn_id,
        f" {extra}" if extra else "",
    )


def live_card_key(call_id: str, span_id: str) -> str:
    """Rungs 1-2 of the tool-card identity precedence: real ``call_id``, else obs ``span_id``, else ``""``.

    THE single owner of that precedence, so the LIVE path (:func:`translate_beat`) and the COLD-MOUNT
    hydration path (:func:`active_tool_calls`, fed by the kernel's live-span index) can never drift.
    Drift here ships a DOUBLE RENDER: a hydrated card keyed on one id and a completion frame keyed on
    another leaves the finished card unresolved next to a hydrated spinner. Rung 3 (the FIFO
    correlator) is live-only and stays at the :func:`translate_beat` call site — it cannot be
    reproduced from a snapshot (a snapshot cannot mint the observer-local synthetic id).
    """
    return call_id or span_id


def active_tool_calls(
    calls: list[OpenToolCall], *, resp_id: str | None, status: str, current_turn: int | None = None
) -> list[dict]:
    """Map the kernel's open tool calls to the ``SessionSnapshot.active_tool_calls`` wire shape.

    NO PRODUCTION CALLER since the web platform's cold-mount snapshot route was removed
    (2026-12-22). Kept deliberately, with its kernel feeders (``LiveSpanIndex.open_calls`` /
    ``current_turn``), for a Qt cold-mount "tool in progress" card (docs/WEB_REMOVAL.md s8).

    One entry per OPEN call, in start order, in the same field vocabulary the live
    ``function_call`` item uses (``name``/``arguments``/``model``/``response_id``) so the frontend
    reducer can build the identical card: ``{call_id, name, arguments, model, response_id,
    started_at, status}``. ``status`` is the caller's verdict for the whole session —
    ``"in_progress"`` while the turn holds the lock, ``"failed"`` for the crash-reconciliation case
    (an open call whose turn is gone).

    Calls with NO card key are DROPPED: their live twin is keyed by a per-observer synthetic id this
    client never saw, so hydrating one would guarantee the double render this mapper exists to
    prevent (the three such emit paths are the claude_code worker progress tap, ``request_tool``'s
    escalated inner invoke, and the synthetic reviewer beats — each only when telemetry is off, since
    an active sink gives them a ``span_id``).

    REVIEWER calls are dropped unconditionally (SOFT-3070), independently of whether they carry a
    key — but as DEFENCE IN DEPTH, not because production puts one here. Both reviewer emit sites
    (``kernel/agent.py::_run_reviewer``, ``review/completion_cycle.py::_beat``) set the beat's
    ``session_id`` to a SYNTHETIC per-review span id, and ``LiveSpanIndex`` keys on ``session_id``,
    so the review opens a call under THAT id and ``open_calls(host)`` never contains a ``reviewing``
    entry in the first place (``current(host)`` likewise keeps naming the host's own tool, or
    ``None`` while it waits on the review — a review does not show up on the Agents-panel self row
    either). The filter is kept because the invariant it leans on lives in two other modules: if
    either emit site ever keyed a beat on the host session, the render-side rule would still hold —
    :func:`translate_beat` emits nothing for a reviewer beat, so no live completion frame could ever
    settle a hydrated one, and it would become precisely the orphan spinner the key-less drop above
    exists to prevent. The kernel index is untouched either way (it still TRACKS the call under the
    span id for the CLI's nested display and the obs span); this is a render-side filter only.

    STALE calls are DROPPED too (SOFT-2842 staleness fix). ``status`` is a single session-wide verdict,
    which is only sound if every entry belongs to the turn that verdict describes — and the index CAN
    leak (a tool abandoned by the dispatch bound never emits its terminal beat; a ``BaseException``
    teardown skips it). ``current_turn`` (``LiveSpanIndex.current_turn``) makes that decidable: an entry
    stamped with an older ``turn_id`` is from a finished turn, so re-stamping it ``in_progress`` would
    render a spinner nothing can ever resolve — exactly the orphan-spinner failure this feature exists
    to prevent — and ``failed`` would flag a red X on a turn that answered fine. Neither is honest, so
    it is dropped. ``current_turn=None`` (no turn ever reported for the session) keeps everything: with
    no reference, staleness is not decidable and we must not guess. An entry with ``turn_id == 0`` is
    likewise never judged (no turn of its own to compare).

    A ``status="in_progress"`` entry with NO ``resp_id`` is DROPPED as well. The frontend groups a card
    under its response id; with none it invents a placeholder group id, which can never equal the real
    response id the live completion frame carries — so unlike every other gap here that one does NOT
    self-heal: no dedupe path (``/items``, the live frame, or scroll) can ever collapse the placeholder
    card into the real one, leaving a permanent orphan spinner beside the real terminal card. A card
    that cannot dedupe is worse than a briefly-absent one, which is the same reasoning that drops the
    key-less entries above. Unreachable in practice (``response.created`` fires on the user-row ack,
    strictly before any tool beat), so this is a guard, not a live path. The ``"failed"`` reconciliation
    entries are deliberately EXEMPT: their turn is by definition gone, so ``resp_id`` is ``None`` BY
    DESIGN there and no live frame will ever arrive to double-render against.
    """
    out: list[dict] = []
    for call in calls:
        if call.tool_name == REVIEW_TOOL_NAME or is_internal_mechanism_tool(call.tool_name):
            continue
        key = live_card_key(call.call_id, call.span_id)
        if not key:
            continue
        if resp_id is None and status == "in_progress":
            continue
        if current_turn is not None and call.turn_id and call.turn_id != current_turn:
            continue
        out.append(
            {
                "call_id": key,
                "name": call.tool_name,
                "arguments": call.args or "{}",
                "model": call.agent_id,
                "response_id": resp_id,
                "started_at": call.started_at,
                "status": status,
            }
        )
    return out


def _hidden_call_notice_frame(event: ActivityEvent, resp_id: str | None) -> tuple[str, dict] | None:
    """The notice item a hidden tool's successful result carries, as a live frame; ``None`` otherwise."""
    notice = hidden_call_notice(event.tool_name, event.result) if event.status == "done" else None
    if not notice:
        return None
    key = live_card_key(event.call_id, event.span_id) or uuid4().hex
    return EVT_ITEM_DONE, {
        "item": {
            "type": "message",
            "id": f"live_{key}_notice",
            "role": "user",
            "content": content_blocks("user", notice),
            "response_id": resp_id,
        }
    }


def translate_beat(event: ActivityEvent, correlator: _CallIdCorrelator, resp_id: str | None) -> tuple[str, dict] | None:
    """Translate one ``ActivityEvent`` to an ``(event_type, data)`` SSE frame.

    The frontend keys tool cards by ``call_id``. Precedence (SOFT-2825), first
    non-empty wins:

    1. ``event.call_id`` — the tool call's REAL transcript id (``tool_use.id``).
       Preferred because it is the ONLY id that also exists on the persisted
       blocks, so the live card and its rehydrated twin collapse into one card
       instead of the reload duplicating it. Exact under parallelism.
    2. ``event.span_id`` — the obs span id (obs3/SOFT-1708), shared by the tool's
       ``starting`` and ``done`` beats and the same id the telemetry sinks see. Exact under
       parallelism, but process-local: it never matches a persisted twin.
    3. ``correlator.start``/``end`` — last-resort synthetic id (both of the above
       are ``""``: no real id at the emit site AND telemetry off). Best-effort
       FIFO per tool name.

    ``agent_id`` rides through as the card's ``model`` so a delegated child's tool
    is attributable.

    Returns ``None`` for a non-terminal status or an ``end`` beat with no open
    ``start`` (both are no-ops on the wire). May mutate ``correlator`` (fallback
    path only), so callers must filter by session BEFORE calling this.

    **The REVIEWER's beats produce nothing (SOFT-3070).** SOFT-2705 made the review a watchable
    step; the reversal is that it is an internal governance step the user never asked for, and a
    card for it is noise in the step rail rather than signal. Both halves of the pair are dropped —
    dropping only the terminal one would leave a spinner nothing could ever settle — and the drop is
    ahead of the correlator so a reviewer ``starting`` cannot open a dangling fallback entry for the
    next same-named ``end`` to pair against. ``active_tool_calls`` drops it on the cold-mount path
    for the same reason, and ``child_session_delta`` already skipped it. The beat itself is
    untouched on the bus: it still carries the CLI's live display and the obs span.
    """
    if event.tool_name == REVIEW_TOOL_NAME:
        return None
    if is_internal_mechanism_tool(event.tool_name):
        return _hidden_call_notice_frame(event, resp_id)
    if event.status == "starting":
        call_id = live_card_key(event.call_id, event.span_id) or correlator.start(event.tool_name)
        # SOFT-1857: the beat carries the tool's args as a bounded, valid-JSON string (serialized at the
        # emit site, never re-truncated here — a truncated JSON would fail the frontend's JSON.parse and
        # silently render {}). No args (claude_code-worker tap) → "{}", as before.
        arguments = event.args or "{}"
        return EVT_ITEM_DONE, {
            "item": {
                "type": "function_call",
                "name": event.tool_name,
                "call_id": call_id,
                "arguments": arguments,
                "status": "in_progress",
                "model": event.agent_id,
                "response_id": resp_id,
            }
        }
    if event.status in ("done", "error"):
        call_id = live_card_key(event.call_id, event.span_id) or correlator.end(event.tool_name)
        if not call_id:
            return None
        is_error = event.status == "error"
        # SOFT-1857: render the tool's real result (or failure text) as the card output — verbatim; it
        # was already bounded once at the emit site. Fall back to the ""/marker default only when the
        # beat carries no result (the claude_code-worker tap).
        output = event.result if event.result is not None else (_ERROR_OUTPUT if is_error else "")
        item = {
            "type": "function_call_output",
            "call_id": call_id,
            "output": output,
            "response_id": resp_id,
        }
        # A per-tool error signal so the frontend flips *this* card to output-error
        # (red X) independently of turn-level failure (SOFT-1858). Added only on the
        # error beat — done frames stay byte-identical.
        if is_error:
            item["is_error"] = True
        return EVT_ITEM_DONE, {"item": item}
    return None


def child_session_delta(event: ActivityEvent, host_session_id: str) -> tuple[str, dict] | None:
    """Translate one ACTIVITY beat to a ``session.child_session.updated`` frame for the Agents panel
    (SOFT-1832 v2), so a row goes live within ~1s instead of on the 15s poll. Emits ONLY on a
    ``"starting"`` beat (the busy transition); ``done``/``error`` are per-tool, not turn-level, so
    they don't flip a row settled — the self row settles on observer teardown (:func:`self_idle_delta`)
    and a delegate settles on the poll (its durable exit_reason).

    The beat is either the host's own (``session_id == host``) → the ``kind='self'`` main row, or a
    delegated child's (``parent_session_id == host``) → that child's row in the PARENT's child-list
    cache. Either way ``conversation_id`` is the host (the cache key) and ``child_session_id`` is the
    row's id. Only fields we KNOW live are sent (the frontend patch leaves omitted fields as-is): the
    live persona (``tool``) + busy for both; the self row also carries its live span as the
    "what it's doing now" preview — unless that span is kernel mechanism
    (:func:`is_internal_mechanism_tool`) — and the ``kind:'self'`` label (so a cold-cache insert is
    still recognised as the main row). A delegate's preview/labels are left to the poll."""
    if event.status != "starting":
        return None
    # SOFT-2705: a reviewer beat (Class-A entry gate) is a transient review STEP, not a child session —
    # its synthetic span has no ``sessions`` row, so the 15s poll's ``background_activity`` could never
    # settle a row we insert here (it would stick busy forever). Since SOFT-3070 the reviewer has no
    # web surface at all (``translate_beat`` drops its card too).
    #
    # What reaches a web user instead, stated honestly — an earlier version of this comment claimed
    # the SOFT-2518 escalation covers it, and it does not:
    #
    # * The DENIAL is durable AND live (SOFT-3070). A blocked call never executes and its denial is
    #   fed back as an ``is_error`` tool_result (``kernel/agent.py``), which ``/items`` projects as a
    #   red-X ``function_call_output`` (``translate._tool_output_items``). It used to be visible ONLY
    #   there — a denied call never reaches ``_invoke_tool``, the ACTIVITY beat source, so no card
    #   appeared until the transcript next hydrated. ``ScigentAgent._emit_denial_beats`` now emits the
    #   ``starting``/``error`` pair for it at the dispatch site, under the GATED TOOL's own name and
    #   carrying the real ``tool_use.id``, so the live card and the rehydrated one collapse on one
    #   ``live_card_key`` instead of the reload adding a second. The card renders through the ordinary
    #   :func:`translate_beat` path below — it is not a reviewer card, and no reviewer card came back.
    # * The SOFT-2518 escalation (the ``session.notification`` rail) is UNATTENDED-ONLY by
    #   construction: ``_audit_worker_call`` accrues an escalation only when ``_turn_unattended``,
    #   which is ``not fold_busy_messages`` — and a web POST turn always folds. So an ATTENDED web
    #   turn produces NO notification, whatever the reviewer decided.
    # * The gate dialogue goes to the reasoning trace (``capture_gate_dialog``), which has NO web
    #   route at all — no endpoint serves it.
    #
    # RESIDUAL GAP, narrowed but not closed: the red-X card now names the blocked tool and shows the
    # denial text the model was given, live. What a web user still cannot read is the reviewer's full
    # DIALOGUE — the rationale behind the verdict — which lives only in the unrouted reasoning trace.
    #
    # Skip the reviewer's own (non-self) beat; a host whose own persona is somehow named "reviewer"
    # is untouched.
    if event.agent_id == "reviewer" and event.session_id != host_session_id:
        return None
    child: dict = {"busy": True, "tool": event.agent_id}
    if event.session_id == host_session_id:
        child["labels"] = {"kind": "self"}
        # The self row is the ONLY row whose preview is a tool NAME (a delegate's is its latest
        # message — ``child_sessions.py::_delegate_to_summary``), so this is where an internal
        # mechanism call leaks onto the host and nowhere else: while the drill ran, the host's main
        # row read "expand_tool_result" under the persona, which is precisely the "step the agent
        # took" claim the transcript filter exists to deny. The child never showed it, so the host
        # and its children disagreed about the same wire.
        #
        # The preview KEY is omitted rather than sent as null because that is what a PATCH means:
        # ``applyChildSessionUpdated`` (chatStore.ts) treats an absent field as "unchanged", so the
        # row keeps naming whatever real step ran last. The 15s poll cannot omit — it ships the whole
        # row — so it says the same thing with ``None`` (``child_sessions.py::_self_to_summary``),
        # and the two are equivalent only because ``MainRow`` holds the last live span while the row
        # is BUSY instead of falling through to the message text. Without that, this half held
        # "query_compound" while a poll landing mid-drill swapped the line to message text: the drill
        # became a visible event on the row, which is the thing being removed here.
        # ``busy``/``tool`` still ride along: the session genuinely is busy and the persona is live,
        # and a drill can be a turn's FIRST tool (a stub survives into a later turn — see the k7
        # reseed round-trip), which is the one case where dropping the frame would leave the main row
        # settled through a running turn until the 15s poll.
        if not is_internal_mechanism_tool(event.tool_name):
            child["last_message_preview"] = event.tool_name
    # A delegate delta deliberately omits ``labels``: the frontend patch replaces labels wholesale,
    # so sending ``{kind:"delegate"}`` here would clobber the richer ``{kind, spawn_kind}`` a later
    # poll set. A cold-cache insert (a beat before the first poll) styles slightly degraded until the
    # poll fills labels in — a brief, self-healing gap, preferred over dropping spawn_kind on updates.
    return EVT_CHILD_SESSION_UPDATED, {
        "conversation_id": host_session_id,
        "child_session_id": event.session_id,
        "child": child,
    }


def child_spawned_delta(host_session_id: str, child_session_id: str, persona: str) -> tuple[str, dict]:
    """The ``session.child_session.updated`` frame for a delegate that has JUST been created.

    The sibling of :func:`child_session_delta` on a different rail. That one translates an ACTIVITY
    beat, so the earliest row it can produce is the child's first TOOL CALL — a child that thinks for
    20s, or answers with no tools at all, produced none and its card waited on ``SubagentsPanel``'s
    15s ``TREE_POLL_MS``. This one is built from the SPAWN itself
    (``delegation/spawn.py::_run_one_brief`` -> ``child_streams.notify_child_spawned``), at the instant
    the child's ``sessions`` row — the very row ``list_child_sessions`` reads — becomes readable.

    Same wire shape as the delegate half of :func:`child_session_delta`, deliberately:

    * ``conversation_id`` is the HOST (the frontend's child-list cache key) and ``child_session_id``
      is the row's own id, so a cold cache inserts and a warm one patches.
    * ``busy=True`` — a spawned child is about to run; the poll settles it from the durable
      ``exit_reason`` and :func:`child_session_delta` keeps it busy in between.
    * ``tool`` carries the resolved persona so the new row names its worker straight away.
    * **No ``labels``.** ``applyChildSessionUpdated`` (chatStore.ts) replaces labels WHOLESALE, so
      sending ``{kind:"delegate"}`` here would clobber the richer ``{kind, spawn_kind}`` a later poll
      sets. The row styles slightly degraded until that poll — the same brief, self-healing gap the
      beat-driven delegate delta already accepts, for the same reason.
    * No ``last_message_preview``: nothing has happened yet, and an omitted key means "unchanged"
      rather than "cleared", so a re-notified row (a resume push) cannot blank a real preview.

    Never carries the host's own row: the caller is delegation's sole child-construction site, so
    ``child_session_id`` is always a real ``spawn_kind='delegate'`` row and never the reviewer's
    row-less wave.
    """
    return EVT_CHILD_SESSION_UPDATED, {
        "conversation_id": host_session_id,
        "child_session_id": child_session_id,
        "child": {"busy": True, "tool": persona},
    }


def self_idle_delta(host_session_id: str) -> tuple[str, dict]:
    """The turn-end ``session.child_session.updated`` for the host's own row: flip the main row
    settled (``busy=False``, span cleared) when the observer tears down, so the panel doesn't stick
    on "working" between the turn ending and the next 15s poll (SOFT-1832 v2)."""
    return EVT_CHILD_SESSION_UPDATED, {
        "conversation_id": host_session_id,
        "child_session_id": host_session_id,
        "child": {"labels": {"kind": "self"}, "busy": False, "last_message_preview": None},
    }


@contextmanager
def activity_observer(
    hub: FramePublisher,
    session_id: str,
    resp_holder: dict,
    loop: asyncio.AbstractEventLoop,
) -> Iterator[None]:
    """Register this session's TWO ACTIVITY subscribers: a SYNC one for its own tool card, an
    async one for the Agents-panel row (SOFT-3154 split; see the subscribe sites for why).

    A beat is this session's when it is emitted BY the session (``session_id``)
    or forwarded from a delegated child of it (obs3/SOFT-1708 sets the child's
    ``parent_session_id`` to this session), so both the host's own tools and its
    sub-agents' tools render in the transcript. Each matching ``ActivityEvent``
    is translated to an SSE frame and published to the session's stream. The beat
    fires on a worker thread while the hub's queues live on ``loop``, so
    publishing is marshaled via ``loop.call_soon_threadsafe`` (same constraint
    ``streaming_callbacks`` has). Deregisters on exit (including on turn failure).

    ``resp_id`` is read **lazily** from ``resp_holder["resp_id"]`` at each beat, not
    bound at construction: the turn's response id is now discovered on the worker
    thread when the user row is acked (``streaming_callbacks`` / ``on_input_consumed``,
    SOFT-1865), which happens *before* any tool beat (tools run inside the model
    loop, strictly after ``_persist_and_ack``), so the holder is populated by the
    time a card is emitted and the card groups under the same response as the deltas
    and terminal message.
    """
    correlator = _CallIdCorrelator()

    def _matches(event: ActivityEvent) -> bool:
        # THIS session's own beats only. A delegated child's card is published by
        # ``session_host/child_stream.py``, whose lifetime is the CHILD's rather than this turn's —
        # required, because a backgrounded delegation (``delegate_task``'s default at depth 0) runs on a
        # daemon thread for minutes and outlives the host turn. The host still gets its own
        # ``delegate_task`` card, which is the link between the two transcripts, and still receives every
        # child's Agents-panel row delta below.
        return event.session_id == session_id or event.parent_session_id == session_id

    def _observe_card(event: ActivityEvent) -> None:
        """The host transcript's own tool card. Runs INLINE on the beat's publisher thread (SOFT-3154).

        This half exists to be ORDERED against the turn's text deltas, which is a property only the
        emitting thread has. ``turns.py``'s ``pub`` queues every ``output_text.delta`` with
        ``call_soon_threadsafe`` straight from the turn worker; the card used to be queued by the
        ACTIVITY drain thread instead, so the two producers raced. Emission order was always right
        (round N's text is published before round N's ``starting`` beat) but DELIVERY order was not —
        one extra thread hop is enough for round N+1's first deltas to reach the loop first, and the
        frontend reducer treats a tool card as a hard text-section boundary (``blockStream.ts``
        ``closeText``), so a late card seals the bubble mid-word. A fast tool widens the window most:
        the tool-cache HIT path emits ``starting``+``done`` back-to-back with no work between them.
        Publishing here puts the card's ``call_soon_threadsafe`` on the loop's ready queue strictly
        after the deltas that preceded it, on the same rail, so the reducer sees emit order.
        """
        if not _matches(event):
            trace_card_drop("host", "not-this-turn", event, observer_session=session_id)
            return
        ensure_open = resp_holder.get("ensure_open")
        if ensure_open is not None:
            ensure_open()
        on_host_transcript = belongs_to_host_transcript(event, session_id)
        frame = translate_beat(event, correlator, resp_holder["resp_id"]) if on_host_transcript else None
        if frame is None:
            # Two very different reasons, and telling them apart is the whole point of the trace.
            # `not-host-transcript` is CORRECT for a delegated child since SOFT-3017 moved its cards
            # to its own stream — so seeing it here means you are tailing the parent and should tail
            # the child instead, not that a card was lost.
            trace_card_drop(
                "host",
                "not-host-transcript" if not on_host_transcript else "no-frame",
                event,
                observer_session=session_id,
                resp_id=resp_holder["resp_id"],
            )
            return
        # SOFT-3017: a tool card is a reasoning-section boundary — the frontend reducer closes its open
        # section on a tool frame, so the server must too, or ``think -> tool -> think`` emits the second
        # thought with no ``started``. Must stay on THIS rail: the reasoning tail it flushes has to be
        # queued before the card frame, which only holds when one thread queues both.
        close_reasoning = resp_holder.get("close_reasoning")
        if close_reasoning is not None:
            close_reasoning()
        # SOFT-3154: fenced like every other loop-marshaled publisher in ``turns.py`` (``pub``,
        # ``pub_reasoning``, ``on_status``). The card was the one exception, and going SYNC is what
        # makes that matter: ``Topic.publish`` snapshots ``list(self._sync_subs)`` at entry, so a
        # call already inside the handler runs to completion after ``unsubscribe`` returns — whereas
        # the drain re-read ``_async_subs`` at DISPATCH time, which silently dropped a beat queued
        # before teardown. Reachable via an ABANDONED tool: ``_dispatch_tools_concurrent`` hits its
        # bound or an interrupt and calls ``ex.shutdown(wait=False, cancel_futures=True)``, leaving
        # the tool alive on a ``scigent-tool`` thread; its terminal beat can then enter here, the
        # snapshot is taken, the turn's ``finally`` runs ``retire()``, and the card would be queued
        # AFTER ``response.completed`` carrying the retired group id (``retire`` sets ``released``
        # but leaves ``resp_holder["resp_id"]``, which ``translate_beat`` above already read).
        # Checked on the emitting thread AND re-checked on the loop, because a bit set here cannot
        # stop a frame ``call_soon_threadsafe`` has already queued.
        if resp_holder.get("released"):
            return

        def publish_if_open(sid: str, event_type: str, data: dict) -> None:
            if resp_holder.get("released"):
                return
            hub.publish(sid, event_type, data)

        marshal_to_loop(loop, publish_if_open, session_id, *frame)

    def _observe_panel(event: ActivityEvent) -> None:
        """The Agents-panel row delta. Stays on the shared drain thread (SOFT-3154).

        SOFT-1832 v2: the row delta ALWAYS goes to the host — the panel listing a session's children
        is the host's, whichever transcript the card itself landed in. It is a side-panel frame, not a
        transcript one: the reducer never treats it as a block boundary, so nothing depends on its
        order relative to the card, and it can keep paying the drain hop.
        """
        if not _matches(event):
            return
        row_delta = child_session_delta(event, session_id)
        if row_delta is not None:
            marshal_to_loop(loop, hub.publish, session_id, *row_delta)

    # SOFT-3154: the card half is deliberately SYNC, against the SOFT-1906 convention that any
    # subscriber "writing to a TCP socket" must be async_=True. That convention does not bind here,
    # because this handler never touches a socket — nor any I/O. Everything it runs on the publisher's
    # thread is in-memory and bounded: a session-id compare, ``ensure_open``/``close_reasoning`` (two
    # RLock sections in ``turns.py`` that only queue work), pure translation, and finally
    # ``marshal_to_loop`` — a ``loop.call_soon_threadsafe``, which appends to the loop's ready queue and
    # returns. The frame is serialized and enqueued by ``FramePublisher.publish`` ON THE LOOP, and the client
    # socket is written by the ``/stream`` generator, also on the loop; neither ever runs here. It is
    # also the exact call the turn worker already makes per streamed token, so it adds no blocking class
    # the kernel's hot path did not already carry. ``LiveSpanIndex`` subscribes sync on the same grounds.
    #
    # The panel delta below stays async, and not because of blocking: it is a SIDE-PANEL frame, not a
    # transcript one, so no reducer boundary depends on its order and there is no ordering to buy by
    # inlining it. It can keep paying the drain hop.
    #
    # ``child_stream.py``'s observer is a DIFFERENT case and this comment used to get it wrong. It
    # publishes to ``event.session_id`` — the emitting session's OWN stream — whose text deltas come
    # straight off that session's worker thread, so it is bit-for-bit the same two-producer race this
    # split just closed for the host, still open for a delegated child's transcript. It is not fixed
    # here because the obstacle is real and unrelated to ordering: ``on_activity`` takes one app-wide
    # lock for every child, so making it sync would serialize every child's tool thread on that lock.
    # Tracked separately; see SOFT-3154's review notes.
    ACTIVITY.subscribe(_observe_card)
    ACTIVITY.subscribe(_observe_panel, async_=True)
    try:
        yield
    finally:
        ACTIVITY.unsubscribe(_observe_card)
        ACTIVITY.unsubscribe(_observe_panel)
        # SOFT-1832 v2: the turn is over — settle the panel's main row (busy=False) so it doesn't
        # stick on "working" until the next poll. Same loop-closed guard as the beat path.
        marshal_to_loop(loop, hub.publish, session_id, *self_idle_delta(session_id))
