"""``SessionHost`` — the in-process composition root the desktop runs over a gateway.

It owns what used to live in the HTTP app factory, minus HTTP:

* the app-lifetime rails (:meth:`SessionHost.start` / :meth:`SessionHost.close`): ``IdleNotify`` on
  ``CHILD_FINISHED`` + ``REVIEW_ESCALATED``, :class:`WakeDrainSubscriber` on ``WAKE_FINISHED``, the
  ``WakeStream`` gateway hook and the ``ChildStreams`` child-stream factory;
* the turn runner (:class:`_TurnRunner`) and its single-flight turn-end drain;
* the session-scoped reads and writes the desktop needs (session list, create/update, transcript
  paging, runtime controls, visible skills) and the six-verb :meth:`SessionHost.post_event`.

Every session-scoped call is checked against the caller identity fixed at construction (the
desktop: ``"local"``); a session that is missing or owned by someone else raises
:class:`~scigent.session_host.errors.SessionNotOwned`, every other refusal is a
:class:`~scigent.session_host.errors.HostRefused`.

Threading: the SYNC methods block on the database and are called from a worker thread, never the
loop thread. :meth:`post_event` is a coroutine scheduled on the loop that owns the publisher.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from uuid import uuid4

import anyio

from scigent.config import ScigentConfig
from scigent.delegation.child_events import CHILD_FINISHED
from scigent.delegation.child_sessions import display_persona
from scigent.gateway.contract import Gateway
from scigent.gateway.events import REVIEW_ESCALATED, WAKE_FINISHED, WakeFinishedEvent
from scigent.gateway.ingress import SessionLifecycleToken
from scigent.gateway.runner import GatewayContext, SessionBusyError, project_label
from scigent.inflight_runs import has_in_flight_run
from scigent.kernel.host_session import is_root_persona as _is_root_persona
from scigent.kernel.intent import SLASH_PATTERN
from scigent.model.runtime_controls import (
    RuntimeControlError,
    RuntimeControlsInitial,
    RuntimeControlsUpdate,
    resolve_runtime_controls,
    runtime_controls_stored_from_row,
    ui_efforts,
    validate_initial_runtime_controls,
    worker_models,
)
from scigent.session_host.activity import activity_observer
from scigent.session_host.child_stream import ChildStreams, child_streams
from scigent.session_host.contract import (
    EventRequest,
    RuntimeControlsPatch,
    RuntimeControlsView,
    SessionCreateRequest,
    SessionListItem,
    SessionUpdateResponse,
    SetActiveDirRequest,
    SkillSummary,
    UpdateSessionRequest,
)
from scigent.session_host.errors import HostRefused, SessionNotOwned
from scigent.session_host.frames import (
    EVT_INPUT_CONSUMED,
    EVT_ITEM_DONE,
    EVT_RESPONSE_COMPLETED,
    EVT_RESPONSE_CREATED,
    EVT_RESPONSE_FAILED,
    EVT_RESPONSE_HEARTBEAT,
    EVT_SESSION_PHASE,
    EVT_SESSION_STATUS,
    EVT_USAGE,
    content_blocks,
    cursor_to_row_id,
    extract_user_text,
    messages_to_items,
    session_phase_event,
    synthesize_session_title,
    user_bubble_event,
)
from scigent.session_host.idle_notify import IdleNotify
from scigent.session_host.publisher import FramePublisher, marshal_to_loop
from scigent.session_host.turns import run_turn_blocking, streaming_callbacks
from scigent.session_host.wake_stream import WakeStream
from scigent.skills.index import get_skills_index
from scigent.state.db import StateDB, get_state_db
from scigent.state.transcript import normalize_public_turn_failure, started_at_to_epoch

logger = logging.getLogger(__name__)

# Cadence of the per-turn `response.heartbeat` liveness beat (SOFT-1873): while a turn is
# generating, `run_one` publishes one every this-many seconds so a consumer can see the turn is in
# flight. NOTE it does NOT detect a hung worker thread — this beat is a loop task independent of the
# worker, so a wedged worker still beats. Module constant (monkeypatchable in tests).
RESPONSE_HEARTBEAT_INTERVAL_S = 15.0

# SOFT-2849/2848: how long `stop_session` waits for an interrupted turn to unwind before it hands
# the close off to a detached task. Bounded because the kernel only honours the stop flag at its loop
# head, which can be a whole tool call away.
_STOP_WAIT_SECONDS = 10.0
# The deferred follow-through's wait. Generous rather than unbounded: abandoning the extract loses
# those findings permanently (SOFT-2266), but a genuinely wedged turn must not pin a task forever.
_STOP_HANDOFF_WAIT_SECONDS = 300.0

# SOFT-3070: which ``sessions.spawn_kind`` values name a session a HUMAN drives from this edge.
# ``None`` = a root/host session; ``fork``/``detach`` = user-created peers (both set
# ``parent_session_id`` as pure LINEAGE, so they are first-class sessions, not sub-agents).
#
# An ALLOWLIST, not a ``!= 'delegate'`` denylist: a denylist on one literal silently admits the NEXT
# machine kind (``review/completion_cycle.py`` already mints real, user-owned
# ``spawn_kind='reviewer'`` rows). A new machine kind is refused by default.
_HUMAN_DRIVABLE_SPAWN_KINDS: frozenset[str | None] = frozenset({None, "fork", "detach"})

# The one refusal a machine-driven session gives a human, shared by every write into one.
_MACHINE_DRIVEN_409 = "this session is run by an agent under its parent, not by you; act on the parent session"


def _session_usage_payload(state_db: StateDB, session_id: str) -> dict[str, object]:
    """The authoritative cumulative usage projection published as ``session.usage``."""
    payload: dict[str, object] = {"conversation_id": session_id}
    try:
        total_cost_usd = state_db.session_visible_cost_usd_if_recorded(session_id)
    except Exception:  # noqa: BLE001 — never fail publication or invent zero on a read fault
        logger.exception("visible session cost read failed for session %s", session_id)
        return payload
    if total_cost_usd is not None:
        payload["total_cost_usd"] = total_cost_usd
    return payload


def _is_machine_driven(session_row: dict[str, Any] | None) -> bool:
    """Whether an agent — not the human at this edge — drives this session.

    THE predicate, in one place, for every door that writes into a session (``post_event``,
    ``update_session``) and for whether runtime controls are editable. Takes the ROW rather than an
    id so a caller that has already read it doesn't pay a second query.

    A missing row reads as ``spawn_kind = None`` → human-driven. Not a hole: every write caller
    runs the ownership check first, which already refuses a session that doesn't exist.
    """
    return (session_row or {}).get("spawn_kind") not in _HUMAN_DRIVABLE_SPAWN_KINDS


def _runtime_controls_view(session_row: dict[str, Any], config: ScigentConfig) -> RuntimeControlsView:
    try:
        stored = runtime_controls_stored_from_row(session_row)
        effective = resolve_runtime_controls(stored, config)
    except RuntimeControlError as exc:
        # The row conflicts with the runtime-control storage contract: one named, non-leaking
        # refusal for both the read projection and the update response view.
        raise HostRefused(
            "conflict", "This session's stored model settings are invalid.", "invalid_stored_runtime_controls"
        ) from exc
    return RuntimeControlsView(
        stored=stored.as_dict(),
        effective=effective.as_dict(),
        models=list(worker_models(config)),
        efforts=list(ui_efforts(config)),
    )


def _runtime_controls_visible(session_row: dict[str, Any], config: ScigentConfig) -> bool:
    """Editable on a human-driven root session (host or code-dev) whose worker provider offers a
    model choice (X1: the provider contract decides, never a backend name)."""
    return (
        not _is_machine_driven(session_row)
        and _is_root_persona(session_row.get("active_agent_id"))
        and bool(worker_models(config))
    )


def _first_tag(tags: object) -> str | None:
    """A session's first tag — the LEGACY list title, now only a fallback (SOFT-2824).

    ``recent_sessions`` returns tags as a space-separated string (or None)."""
    return tags.split()[0] if isinstance(tags, str) and tags.split() else None


def _page_envelope(items: list, *, has_more: bool = False, serialize: Callable[[Any], dict] | None = None) -> dict:
    """The paginated-list shape every collection read returns.

    ``items`` are models with ``.id``; ``first_id``/``last_id`` are the ids of the first/last item in
    the page. ``serialize`` maps each item to its dict (default ``.model_dump()``).
    """
    to_wire = serialize or (lambda i: i.model_dump())
    return {
        "object": "list",
        "data": [to_wire(i) for i in items],
        "first_id": items[0].id if items else None,
        "last_id": items[-1].id if items else None,
        "has_more": has_more,
    }


# One exclusive cursor, read in the direction of travel — ``load_transcript_page``'s own
# convention: ``desc`` selects ``id < cursor``, ``asc`` selects ``id > cursor``.
_TranscriptPageReader = Callable[[int, int, Literal["asc", "desc"]], tuple[list[dict[str, Any]], bool]]


def _projected_transcript_cursor_page(
    read_page: Callable[[int, int | None, Literal["asc", "desc"]], tuple[list[dict[str, Any]], bool]],
    project_page: Callable[[list[dict[str, Any]]], list[Any]],
    *,
    limit: int,
    after: int | None,
    order: Literal["asc", "desc"],
) -> tuple[list[Any], bool]:
    """Read until a raw cursor page has something visible or the transcript is exhausted.

    Transcript pagination is row-based, while projection may intentionally omit a row. Advancing
    with the last raw id prevents an omitted page from reporting more rows without an item cursor
    the caller can echo.
    """
    cursor = after
    while True:
        rows, has_more = read_page(limit, cursor, order)
        items = project_page(rows)
        if items or not has_more or not rows:
            return items, has_more
        cursor = int(rows[-1]["id"])


def _fill_projected_transcript_window(
    read_page: _TranscriptPageReader,
    project_page: Callable[[list[dict[str, Any]], Literal["asc", "desc"]], list[Any]],
    rows: list[dict[str, Any]],
    more_older: bool,
    more_newer: bool,
    *,
    limit: int,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Replace a projected-empty raw window with its nearest visible neighbor page."""
    if project_page(rows, "asc") or not rows:
        return rows, more_older, more_newer

    directions: list[tuple[Literal["asc", "desc"], int]] = []
    if more_newer:
        directions.append(("asc", int(rows[-1]["id"])))
    if more_older:
        directions.append(("desc", int(rows[0]["id"])))

    for direction, initial_cursor in directions:
        cursor = initial_cursor
        while True:
            page_rows, page_has_more = read_page(limit, cursor, direction)
            if not page_rows:
                break
            if project_page(page_rows, direction):
                oldest_first = page_rows if direction == "asc" else list(reversed(page_rows))
                if direction == "asc":
                    return oldest_first, more_older, page_has_more
                return oldest_first, page_has_more, more_newer
            if not page_has_more:
                break
            cursor = int(page_rows[-1]["id"])
    return [], False, False


def _transcript_window_around(
    read_page: _TranscriptPageReader, around: str, window: int
) -> tuple[list[dict[str, Any]], bool, bool]:
    """The window CONTAINING ``around``, oldest-first, plus a ``has_more`` for each side.

    TWO bounded cursor pages that meet at the anchor, not a slice of the whole transcript: the half
    above it read backwards, then the anchor itself and the half below read forwards (ids are
    integers, so an exclusive ``> anchor - 1`` is ``>= anchor``). An anchor the transcript does not
    have needs no special case: the two bounds meet where it WOULD have been, and an anchor past its
    end lands the window on the tail — a stale link opens the session rather than a failure.

    The two ``has_more`` flags are returned SEPARATELY: a live view has to know whether the
    transcript continues BELOW the window ("parked on an anchor with newer turns behind it" vs
    "joined to the live tail").
    """
    anchor = cursor_to_row_id(around)
    if anchor is None:
        raise HostRefused(
            "invalid",
            "around must be a message id like msg_8123.",
            {"error": "invalid_anchor", "message": "around must be a message id like msg_8123."},
        )
    window = max(1, min(window, 200))
    # `max(1, …)`: a window of 1 must still be a legal limit — the store refuses limit < 1.
    above, more_above = read_page(max(1, window // 2), anchor, "desc")
    below, more_below = read_page(max(1, window - len(above)), anchor - 1, "asc")
    return list(reversed(above)) + below, more_above, more_below


def _recent_session_items(
    gateway: Gateway,
    *,
    limit: int,
    include_archived: bool,
    caller_user_id: str | None = None,
    is_delegating: Callable[[str], bool] | None = None,
) -> list[SessionListItem]:
    """The session-list rows, built from ``gateway.recent_sessions()``.

    ``started_at`` is the only recency signal ``recent_sessions`` exposes; it is parsed to epoch
    seconds and mirrored into ``updated_at`` (no last-active column yet — a gateway/schema
    follow-up).
    """
    return [
        SessionListItem(
            id=r["id"],
            archived=bool(r.get("archived", False)),
            # SOFT-2824: the first-message title when the row has one, else the legacy first-tag
            # fallback for rows seeded before it existed.
            title=r.get("title") or _first_tag(r.get("tags")),
            # DISPLAY: the project's LABEL, never its identity (see `project_label`).
            project_name=project_label(r),
            agent_id=(persona := r.get("active_agent_id") or "scigent_host"),
            agent_name=persona,
            display_name=display_persona(persona),
            active_dir=r.get("active_dir") if isinstance(r.get("active_dir"), str) else None,
            created_at=(epoch := started_at_to_epoch(r.get("started_at"))),
            updated_at=epoch,
            # SOFT-2841 / SOFT-3410: `is_running` and `has_active_ingress` are cheap non-blocking
            # probes; a claimed drain seed briefly owns no turn lock but is still runnable work.
            # SOFT-3017: a DELEGATE holds no gateway lock, so `is_delegating` is what reports a
            # working delegate as running.
            status="running"
            if gateway.is_running(r["id"])
            or gateway.has_active_ingress(r["id"])
            or (is_delegating is not None and is_delegating(r["id"]))
            else "idle",
        )
        for r in gateway.recent_sessions(
            caller_user_id=caller_user_id,
            limit=limit,
            include_archived=include_archived,
        )
    ]


def _visible_skill_summaries(config: ScigentConfig) -> list[SkillSummary]:
    """Slash-invocable skills to advertise (SOFT-2848).

    Mirrors the set the gateway seeds into every agent's ``_known_skills``
    (``get_skills_index(config, user_id="local", project_id="default").list_all()``),
    so what the UI offers is what the kernel can actually resolve. ``name`` is the slash token
    (``slash or name``) because that is what the user types and what ``SkillScope.resolve_slash``
    matches first. This is the GATEWAY-wide visible set, not a per-session scope.
    """
    entries = get_skills_index(config, user_id="local", project_id="default").list_all()
    return [SkillSummary(name=(e.slash or e.name), description=(e.description or "")) for e in entries]


class _LazyStateDB:
    """``get_state_db(config)`` resolved on first attribute access.

    The rails take a ``StateDB`` at construction but touch it only when an event arrives, so
    :meth:`SessionHost.start` does no database work (and a host over a fake gateway never needs
    one)."""

    def __init__(self, config: ScigentConfig) -> None:
        self._config = config

    def __getattr__(self, name: str) -> Any:
        return getattr(get_state_db(self._config), name)


@dataclass(slots=True)
class _DrainSeedDurability:
    """Positive durability evidence for one destructively popped drain seed.

    ``streaming_callbacks`` owns the holder and records ``user_row_id`` only after the real
    append-time ack. A missing id is deliberately ambiguous and therefore remains fail-safe.
    """

    response_holder: dict[str, Any] | None = None

    def bind(self, response_holder: dict[str, Any]) -> None:
        self.response_holder = response_holder

    @property
    def is_durable(self) -> bool:
        return bool(self.response_holder is not None and self.response_holder.get("user_row_id") is not None)


@dataclass(frozen=True, slots=True)
class _TurnRunner:
    """Runs one session's turns and its turn-end drain, publishing the full live frame lifecycle.

    Lifted out of ``post_event`` (SOFT-2278) so a drain can be spawned from OUTSIDE an event — the
    wake-drain rail needs one. Cheap and stateless — construct one per turn or per spawn;
    ``host._drain_tasks`` (NOT an instance field) is the host-wide single-flight registry, so two
    runners for the same session still cannot spawn two drains.

    Deliberately takes NO ``loop``: :meth:`run_one` is a coroutine and therefore always executes ON
    the loop (awaited from ``post_event``, or from the drain task), so it resolves the loop itself.
    """

    host: SessionHost
    session_id: str
    lifecycle_token: SessionLifecycleToken | None = None

    async def run_one(
        self,
        turn_text: str,
        *,
        durability_probe: _DrainSeedDurability | None = None,
        load_only: bool = False,
    ) -> None:
        """Run ONE turn (turn 1, or a turn-end drain follow-up) and publish its full frame lifecycle.

        FRESH streaming_callbacks/activity_observer/heartbeat per call — they are set-once holders,
        so reusing them would stream this turn under the previous turn's response group
        (double-render/mis-group). Owns its OWN try/except/finally, so a provider error closes only
        THIS turn (response.failed + usage) and never escapes to strand a sibling drain turn or hang
        the loop (SOFT-2268)."""
        host, session_id = self.host, self.session_id
        gateway = host.gateway
        # SOFT-2841: publish "running" the moment this turn is ADMITTED — the very first line
        # of this method, before anything else (streaming_callbacks, run_turn_blocking) — so it
        # is the turn's first frame on the wire, full stop. This is what lights the vendored
        # "Working…" shimmer immediately on send instead of leaving the user with silence until
        # the first delta (2-15s later, per the investigation this issue is based on).
        # `conversation_id` is REQUIRED, not decorative: the frontend's sse.ts parser
        # (parseSseEvent's `session.status` branch) silently drops the whole frame -- returns
        # null, no error, no console warning -- if it isn't a non-empty string. Confirmed live,
        # headed: the very first implementation of this fix omitted it and the shimmer never
        # lit despite the frame reaching the browser (visible in the network tab) -- exactly
        # the class of bug a unit test asserting only the raw payload cannot catch, since
        # the payload WAS internally consistent; only the frontend's own required-field
        # contract was violated.
        host.publisher.publish(session_id, EVT_SESSION_STATUS, {"status": "running", "conversation_id": session_id})

        phase_cleared = False

        def clear_phase() -> None:
            """Publish the phase rail's `label: None` clear exactly once for this turn.

            Idempotent because two call sites cover three exits, and the terminal `session.status`
            frame must stay LAST on every one of them (a client reading status off the tail of a
            turn's frames -- and `test_events.py` -- depends on that).

            The asymmetry is the reason this helper exists. On SUCCESS the terminal `idle` frame is
            published after the try/finally, so the `finally` call already lands ahead of it. On
            FAILURE the path returns from inside `except`, which runs `finally` AFTER its terminal
            `failed` frame -- so relying on `finally` alone would order the clear last and strand a
            client that tears down on the terminal frame. Hence the explicit call in `except`, with
            `finally` left as the catch-all for the exit that emits no terminal frame at all (a
            CANCELLED turn, where the posting client disconnected).
            """
            nonlocal phase_cleared
            if phase_cleared:
                return
            phase_cleared = True
            # Fence the worker/tool-thread publisher during the same synchronous teardown as the
            # clear. A queued status cannot run until this coroutine yields, so the relative order
            # of these two lines is not the safety property: the fence must be closed before the
            # loop regains control, when its wrapper drops the late phase.
            resp_holder["close_phase"]()
            # SOFT-3017: fence the REASONING publisher on the same teardown, for the same reason. An
            # orphaned worker (a client that disconnected mid-turn) keeps streaming thinking, and its
            # frames would otherwise land after this turn's `response.completed` — or, on the ack-skip
            # path, mint a whole new `response.created` after it, which the reducer renders as a new
            # turn bubble holding only a thinking block. Ride this helper because it is the one
            # teardown point EVERY path reaches (success, the explicit `except` call, and the
            # `finally` backstop that owns cancellation — see the docstring above).
            resp_holder["close_thinking"]()
            host.publisher.publish(session_id, EVT_SESSION_PHASE, session_phase_event(session_id, None))

        loop = asyncio.get_running_loop()
        # The turn's live lifecycle uses PERSISTED wire ids so a reconnect re-hydration (the frontend
        # dedupes by item id) collapses the live copy and the reloaded /items row into one turn
        # (SOFT-1865). streaming_callbacks emits session.input.consumed + response.created from
        # on_input_consumed — on the worker thread, once the user row is durable — under
        # resp_row_<user_rowid>, returning resp_holder so this coroutine and the activity observer
        # read the same id. Created and terminal response ids MUST match (the reducer dedups streamed
        # text against the terminal message by response_id).
        cbs, resp_holder = streaming_callbacks(host.publisher, session_id, loop, turn_text)
        if durability_probe is not None:
            durability_probe.bind(resp_holder)

        # The ActivityBus observer (SOFT-1831) reads resp_holder LAZILY at tool-beat time. Entered
        # INSIDE run_turn_blocking under the per-session lock, so its lifetime nests within the turn's.
        activity_cm = activity_observer(host.publisher, session_id, resp_holder, loop)

        async def _pump_response_heartbeats() -> None:
            # Per-turn liveness (SOFT-1873): while this turn runs, publish a beat so the
            # client sees the server is alive and the turn is in flight. A mid-turn gap
            # = a dead transport or downed server (the client's watchdog reconnects), NOT
            # a hung worker — this beat is a loop task independent of the worker thread,
            # so a wedged worker still beats. Runs alongside the idle session.heartbeat
            # (equal cadence, both fire during a turn — independent liveness facts).
            #
            # SCOPED TO AN OPEN RESPONSE (Session → turn → delta): a `response.*` beat
            # must nest INSIDE a response, so we only emit once resp_id is set (i.e. after
            # response.created, published by on_input_consumed). Before the ack fires the
            # turn is silent and the queue idle, so the Session-level session.heartbeat
            # covers that gap — the two levels hand off cleanly instead of emitting a
            # turn-level beat for a response that doesn't exist yet. Cancelled the instant
            # the turn returns (before response.completed).
            while True:
                try:
                    await asyncio.sleep(RESPONSE_HEARTBEAT_INTERVAL_S)
                    resp_id = resp_holder["resp_id"]
                    if resp_id is None:
                        continue  # no response open yet — session.heartbeat keeps the socket warm
                    host.publisher.publish(
                        session_id,
                        EVT_RESPONSE_HEARTBEAT,
                        {"response": {"id": resp_id}, "server_time": time.time()},
                    )
                except Exception:  # noqa: BLE001 — defensive; body is non-throwing today
                    # Never let a beat failure re-raise at `await hb_task` in the finally:
                    # that would propagate out and SKIP the terminal response.completed on
                    # an otherwise-successful turn, hanging the client until its watchdog
                    # reconnects. Log, stop the beat; the idle session.heartbeat still covers
                    # liveness. CancelledError (the intended stop) is a BaseException, so it
                    # is NOT caught here and still cancels the task cleanly.
                    logger.exception("response.heartbeat pump failed for session %s; stopping beat", session_id)
                    return

        hb_task = asyncio.create_task(_pump_response_heartbeats())
        turn_completed = False
        ingress_settled = False
        try:
            outcome = await anyio.to_thread.run_sync(
                run_turn_blocking,
                gateway,
                session_id,
                turn_text,
                cbs,
                activity_cm,
                None,
                self.lifecycle_token,
                load_only,
            )
            turn_completed = True
        except Exception as exc:
            # A turn genuinely can raise (e.g. a non-resume provider error re-raises in the
            # kernel). The turn's result — success or failure — reaches the client over the publisher,
            # never as post_event's return value. Without a terminal frame a consumer loops
            # on q.get() forever and the browser sits in perpetual "typing", so always close the
            # turn out with a failure frame + usage. Returns from run_one (this turn is done),
            # NOT from post_event — so the turn-end drain below still runs on a failed turn 1
            # (SOFT-2268: a message typed during a failing turn must not be lost).
            #
            # Open a response before failing it: on the rare best-effort-ack path (agent.py
            # _persist_and_ack skipped on_input_consumed on a transient write) resp_holder is
            # still None and no response.created was emitted, so mint one — else response.failed
            # closes a response the client never received.
            logger.exception("turn failed for session %s", session_id)
            resp_id = resp_holder["resp_id"]
            if resp_id is None:
                resp_id = f"resp_{uuid4().hex}"
                host.publisher.publish(session_id, EVT_RESPONSE_CREATED, {"response": {"id": resp_id}})
            # Flush the final reasoning tail BEFORE the terminal failure frame (a client may stop
            # consuming this response the moment it sees `response.failed`) — but do it with
            # `close_thinking` alone, NOT by hoisting `clear_phase()`. Hoisting it inverted the phase
            # rail's own documented ordering (see `clear_phase`) — a regression in one rail taken on
            # behalf of another. `close_thinking` is idempotent, so `clear_phase`'s later call is a no-op.
            resp_holder["close_thinking"]()
            public_failure = normalize_public_turn_failure(exc)
            host.publisher.publish(
                session_id,
                EVT_RESPONSE_FAILED,
                {
                    "response": {"id": resp_id},
                    "error": {"type": public_failure["code"], "message": public_failure["message"]},
                },
            )
            host.publisher.publish(
                session_id,
                EVT_USAGE,
                _session_usage_payload(host.state_db(), session_id),
            )
            clear_phase()
            # Settle and test quiescence under the ingress mutex. A queued successor keeps the
            # session running; publishing failed here would make the client sweep its accepted bubble.
            gateway.settle_ingress(
                session_id,
                success=False,
                publish_terminal=lambda: host.publisher.publish(
                    session_id,
                    EVT_SESSION_STATUS,
                    {"status": "failed", "conversation_id": session_id},
                ),
            )
            ingress_settled = True
            return
        finally:
            # Cancellation is the one BaseException path not handled above. Release any fresh
            # pre-persist reservation (or retain durable evidence) without inventing a terminal frame.
            if not ingress_settled:
                gateway.settle_ingress(
                    session_id,
                    success=turn_completed,
                    publish_terminal=lambda: None,
                )
            # Stop the per-turn liveness beat the moment the turn ends (success OR failure). finally
            # fires before the success path below, so the terminal/completed frames aren't
            # interleaved with a heartbeat.
            hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hb_task
            # Authoritative turn-end: drop the in-flight-text replay buffer (SOFT-1888). Normally
            # cleared by the response.completed/failed frame, but if this coroutine is CANCELLED
            # (posting client disconnects mid-turn) those frames are skipped — without this an
            # abandoned turn's partial text would resurrect a phantom bubble on a later reconnect.
            # Runs on all paths (success/failure/cancel).
            host.publisher.end_inflight(session_id)
            # Catch-all CLEAR of the phase rail (session.phase, the on_status channel wired in
            # turns.streaming_callbacks). A phase label is transient — it describes what the turn is
            # doing RIGHT NOW — so it must not outlive the turn that announced it, or a stale
            # "compressed" sits frozen under the shimmer forever. Idempotent: on the
            # success and failure paths the clear has already been published ahead of their terminal
            # `session.status` frame, and this call is a no-op. It does real work only for a
            # CANCELLED turn (posting client disconnected), which emits no terminal frame at all.
            clear_phase()
        # AFTER the turn. Normally on_input_consumed already emitted session.input.consumed +
        # response.created and a delta/tool opened the response, so resp_holder is fully populated.
        # The two guards below only fire on the rare best-effort-ack path (the append ack was
        # skipped though the turn succeeded — agent.py _persist_and_ack):
        #   1. If the user bubble was never committed live, commit it under the persisted anchor id
        #      from the under-lock tail read, or it duplicates on reconnect. (Independent of (2).)
        #   2. If NO response was ever opened (ack skipped AND no delta/tool beat — an empty/instant
        #      turn), open one now, or the client renders a terminal + completed for a response it
        #      never received.
        # Bubble-then-response mirrors the normal on_input_consumed order (consumed → created).
        if getattr(outcome.result, "suppress_output", False):
            gateway.settle_ingress(
                session_id,
                success=True,
                publish_terminal=lambda: host.publisher.publish(
                    session_id,
                    EVT_SESSION_STATUS,
                    {"status": "idle", "conversation_id": session_id},
                ),
            )
            return
        if not load_only and not resp_holder["bubble_committed"] and outcome.anchor_item_id is not None:
            host.publisher.publish(session_id, EVT_INPUT_CONSUMED, user_bubble_event(outcome.anchor_item_id, turn_text))
        resp_id = resp_holder["resp_id"]
        if resp_id is None:
            resp_id = outcome.resp_group_id or f"resp_{uuid4().hex}"
            host.publisher.publish(session_id, EVT_RESPONSE_CREATED, {"response": {"id": resp_id}})
        # The terminal message carries the PERSISTED row id (msg_<rowid>) so a reconnect re-hydration
        # dedupes it by id (SOFT-1865); response_id byte-equals the created id, and content is an
        # output_text block array (omnigent's parseOutputItem only accepts this shape). Then
        # completed, then usage (conversation_id present or the frontend drops the frame and the cost
        # renders as NaN). terminal_item_id is None only if the tail read found no row (logged).
        host.publisher.publish(
            session_id,
            EVT_ITEM_DONE,
            {
                "item": {
                    "type": "message",
                    "id": outcome.terminal_item_id or f"msg_live_{uuid4().hex}",
                    "response_id": resp_id,
                    "content": content_blocks("assistant", outcome.result.text),
                }
            },
        )
        host.publisher.publish(session_id, EVT_RESPONSE_COMPLETED, {"response": {"id": resp_id}})
        host.publisher.publish(
            session_id,
            EVT_USAGE,
            _session_usage_payload(host.state_db(), session_id),
        )
        # SOFT-3410: a terminal assistant answers every folded admission in this turn. Settlement,
        # active-ingress recheck, and the optional idle publish are one ingress-mutex operation, so
        # there is no idle edge while admitted runnable queue work remains.
        gateway.settle_ingress(
            session_id,
            success=True,
            publish_terminal=lambda: host.publisher.publish(
                session_id,
                EVT_SESSION_STATUS,
                {"status": "idle", "conversation_id": session_id},
            ),
        )

    async def drain(self) -> None:
        """Turn-END drain (SOFT-2268), run as a DETACHED task: deliver messages typed mid-turn on
        the single-iteration `claude_code` host, which the kernel loop head never re-drains. Seeds
        each follow-up turn from pop_pending_seed (the kernel loop head folds the remainder of that
        turn's queue) and loops until the queue drains empty — outcome/None-driven, so an all-blank
        queue terminates. Detached from the triggering event, so a turn-1 client disconnect can't
        strand the queue; single-flight per session (spawn guard below). Best-effort: a failure in a
        drained turn is already closed out by run_one; a failure HERE (e.g. pop_pending_seed) must
        not crash the loop — log and stop; the remainder rides the next real turn.

        SOFT-2436: ``pop_pending_seed`` is a DESTRUCTIVE read with no durable handoff — once popped,
        the user's message exists ONLY in the ``seed`` local below. This task is DETACHED, and
        host shutdown waits for in-flight turns, not detached tasks: at teardown
        this task is cancelled with a live seed in hand. ``CancelledError`` is a ``BaseException``, so
        the ``except Exception`` below never saw it and the message vanished with no row, no reply and
        no log. Both unwind paths now account for the in-hand seed (see the handlers).

        The real callback holder supplies one-sided durability evidence: a non-None ``user_row_id``
        follows the committed append, while a missing id is only "not observed" and stays recoverable.
        A transient append-ack failure can still be followed by a successful final turn flush without
        populating the holder; that accepted ambiguity can produce a false warning/duplicate, never a
        silent drop. A fresh probe per seed prevents one row's evidence from authorizing the next."""
        seed: str | None = None
        durability_probe: _DrainSeedDurability | None = None
        try:
            while (seed := self.host.gateway.pop_pending_seed(self.session_id)) is not None:
                durability_probe = _DrainSeedDurability()
                await self.run_one(seed, durability_probe=durability_probe)
                # Reset the seed and its evidence together. A later pop failure cannot mis-report this
                # delivered message, and evidence from this seed cannot authorize the next one.
                seed = None
                durability_probe = None
        except asyncio.CancelledError:
            # Shutdown (or any cancellation) landed while a destructively popped seed was in flight.
            # Positive row-id evidence means the seed is already durable even though run_one did not
            # return; missing evidence remains fail-safe and recoverable.
            #
            # When no durable row id was observed, LOG BEFORE recovery: this is the only bookkeeping
            # that survives the process. A re-queue is worthless at shutdown — `_pending_queue` is
            # in-RAM and dies with the process — so the log line IS the recovery artifact, and it
            # carries the full message text so the session's lost input can be reconstructed.
            #
            # Then ALSO re-queue, best-effort: cancellation is not always shutdown (a caller can
            # cancel this task while the process lives on), and in that case handing the seed back to
            # the gateway's queue rail lets a later turn/drain deliver it for real. `submit` is the
            # same lockless queue write post_event uses, no DB touch, tolerant of an absent agent; it goes
            # to the TAIL, which only loosens ordering that is already loose. It is wrapped because
            # nothing here may pre-empt the re-raise below.
            seed_at_risk = seed is not None and (durability_probe is None or not durability_probe.is_durable)
            if seed_at_risk:
                logger.warning(
                    "turn-end drain cancelled holding an un-delivered queued message for session %s: %r",
                    self.session_id,
                    seed,
                )
                try:
                    self.host.gateway.submit(self.session_id, seed)
                except Exception:  # noqa: BLE001 — best-effort; the log above is the durable record
                    logger.exception("re-queue of the cancelled drain seed failed for session %s", self.session_id)
            # ALWAYS re-raise: swallowing a cancellation would make this task un-cancellable and
            # hang the host's shutdown (and break any other cancel-based control flow).
            raise
        except Exception:  # noqa: BLE001 — a detached task must never crash the event loop
            # Same loss shape on the ordinary-exception path: if run_one blew up (or pop_pending_seed
            # did with a seed still in hand), name the message only when no durable row id was observed.
            seed_at_risk = seed is not None and (durability_probe is None or not durability_probe.is_durable)
            if seed_at_risk:
                logger.warning(
                    "turn-end drain lost an un-delivered queued message for session %s: %r", self.session_id, seed
                )
            logger.exception("turn-end drain failed for session %s", self.session_id)

    def maybe_spawn_drain(self) -> None:
        """Spawn the turn-end drain if there is something to drain and nothing already draining.

        MUST be called ON the event loop: the check-set-spawn below has no ``await`` between the
        guard and ``create_task``, which is exactly what makes it atomic (and what keeps
        ``host._drain_tasks`` loop-confined). An off-loop caller must marshal the WHOLE call,
        not just the ``create_task``, or single-flight breaks."""
        host, session_id = self.host, self.session_id
        gateway = host.gateway
        # Deliver anything typed mid-turn. Detached + single-flight: spawn a drain task only if one
        # isn't already running for this session (two concurrent turn-1s for the same session would
        # otherwise each spawn one). The running task re-checks pop_pending_seed, so it picks up
        # messages queued after it started; a second task is never needed. The check-set-spawn has
        # no await between the guard and create_task, so it is atomic on the single-threaded loop.
        # A finished drain whose done-callback has not run yet is not a consumer: its loop already
        # returned on an empty queue, so an input admitted after that last pop would be stranded (GW-1).
        existing = host._drain_tasks.get(session_id)
        if existing is not None and existing.done():
            host._drain_tasks.pop(session_id, None)
        if gateway.has_pending(session_id) and session_id not in host._drain_tasks:
            try:
                drain_task = asyncio.create_task(self.drain())
            except RuntimeError as exc:
                # TWO different RuntimeErrors land here and the distinction matters: "Event loop is
                # closed" (the loop closing on server shutdown while this turn unwinds — benign:
                # there's nothing to drain into and the queue is lost on shutdown regardless) and "no
                # running event loop" (an off-loop caller violated the loop-affinity contract in the
                # docstring above — a BUG that strands the queue exactly the way SOFT-2268 set out to
                # fix, and one that otherwise presents as "there was nothing to drain"). Still
                # swallowed, so a spawn failure can't mask a propagating CancelledError in the
                # finally, but no longer silent.
                #
                # Logged as ONE line carrying `%r` rather than a traceback, deliberately: the web
                # adapter's house rule for loop-close swallows is "no traceback" — pinned by
                # test_web_activity.py::test_beat_after_loop_close_is_silent_noop ("not an
                # ERROR-per-beat traceback from the marshal") and
                # test_idle_notify.py::test_the_loop_closing_between_the_check_and_the_call_is_swallowed.
                # The repr IS the discriminator between the two cases, so it does the diagnostic job a
                # traceback would, without the spray those tests forbid. WARNING (not omnigent's debug
                # in the equivalent guard, ``runner/resource_registry.py``'s
                # ``loop.call_soon_threadsafe(_schedule)``) because upstream's guard only ever covers
                # the benign shutdown path while this one doubles as the tripwire for the bug, and
                # debug is invisible at default prod levels. This fires at most once per session per
                # shutdown, so unlike the per-beat rails above it cannot spray.
                logger.warning("turn-end drain spawn skipped for session %s; %r", session_id, exc)
                return
            host._drain_tasks[session_id] = drain_task

            # A finished task may be replaced before its callback runs (see the done() check above),
            # so remove the entry only if it is still this task.
            def _forget(task: asyncio.Task, _drains: dict = host._drain_tasks, _sid: str = session_id) -> None:
                if _drains.get(_sid) is task:
                    _drains.pop(_sid, None)

            drain_task.add_done_callback(_forget)


def _abandon_admission(host: SessionHost, session_id: str, text: str, admission: Any) -> None:
    """Hand on an admission whose ``post_event`` was cancelled before it reached a consumer. ON the loop.

    ``queued``: the turn or drain seen at admit time may have settled meanwhile (GW-1), so spawn the
    drain if idle. ``fresh``: no turn will run it, so release the reservation; otherwise it pins the
    session active and dedupes every retry of the same text.
    """
    disposition = getattr(admission, "disposition", None)
    if disposition == "queued":
        _spawn_drain_if_idle(host, session_id)
    elif disposition == "fresh":
        try:
            host.gateway.release_admission(session_id, text)
        except Exception:  # noqa: BLE001 — must not mask the propagating cancellation
            logger.warning("releasing a cancelled admission failed for session %s", session_id, exc_info=True)


def _spawn_drain_if_idle(host: SessionHost, session_id: str) -> None:
    """Drain a stranded queued message, but only when no turn owns the session. Runs ON the loop.

    Two callers: :class:`WakeDrainSubscriber` (a message typed during a wake, SOFT-2544) and
    ``post_event``'s ``queued`` admission (GW-1: the consumer seen before the off-loop admit settled
    meanwhile), including that admission's cancellation path (:func:`_abandon_admission`).

    ★ **Insight — this whole function is the unit that must be marshalled, guards included.**
    ``maybe_spawn_drain`` is atomic only because nothing awaits between its
    ``has_pending``/``drain_tasks`` check and ``create_task``. Evaluating a guard on the caller's
    thread instead would place it one ``call_soon_threadsafe`` hop before the spawn, and a post_event
    landing inside that hop would be missed — re-stranding the very message this rail exists to
    rescue. Every guard is therefore re-derived here, on the loop, together with the spawn. It is
    also why the event carries no ``has_pending`` verdict (see ``scigent.gateway.events``).

    ★ **Insight — the ``is_running`` guard is load-bearing, not defensive.** A wake-end signal can
    arrive while a turn owns the session: ``inject_turn`` now checks its rail under the lock, but it
    releases that lock before publishing, and a user turn can acquire it during the async
    publish-to-subscriber hop. Draining then would ``pop_pending_seed`` a message out from under the
    turn that was about to fold it at its next loop head — a real loss whenever the kernel drives a
    multi-iteration loop, and the defect that disqualified two earlier designs for SOFT-2544.
    Standing down costs nothing: the running turn folds the message itself, its ``post_event`` ``finally``
    drains the remainder, and the next wake re-arms this check.
    """
    if host.gateway.is_running(session_id):
        return
    _TurnRunner(host=host, session_id=session_id).maybe_spawn_drain()


class WakeDrainSubscriber:
    """``WAKE_FINISHED`` subscriber that drains a message stranded by a wake (SOFT-2544).

    A user can type while an autonomous wake holds the session lock. ``post_event`` routes that
    message to ``gateway.submit`` and returns, so the turn-end drain in its ``finally`` never runs —
    a wake is not a post_event. Since SOFT-2278 step 2 the wake's own loop head declines to fold it
    either, so it sits in the kernel queue with **no consumer** until the user sends again. This is
    the consumer; :func:`_spawn_drain_if_idle` is the part that runs on the loop.

    Takes ``loop`` explicitly, like the ``IdleNotify`` it is registered beside. This subscriber
    exists only between ``SessionHost.start`` and ``close``, and ``start`` captures the loop
    immediately before constructing it. (``_TurnRunner`` resolves the loop itself, because
    ``post_event`` is reachable without ``start``.)
    """

    def __init__(self, host: SessionHost, loop: asyncio.AbstractEventLoop) -> None:
        self._host = host
        self._loop = loop
        self._closed = threading.Event()

    def close(self) -> None:
        """Make every subsequent invocation a no-op, at BOTH hops. Called at teardown BEFORE
        unsubscribing.

        That order is load-bearing, for the reason ``IdleNotify.close()`` states: ``Topic``
        snapshots its subscriber list before dispatching and the ``async_=True`` drain thread may
        still hold a queued backlog, so a call already entered runs to completion *after*
        ``unsubscribe`` returns.

        Without the flag such a straggler sails past ``marshal_to_loop``'s ``is_closed()`` guard —
        the loop is not closed yet during host shutdown — and ``pop_pending_seed``
        takes the message **destructively** (``deque.popleft``) to seed an LLM turn on a loop that
        is closing, against a gateway mid-shutdown. For the sibling notifier a straggler costs a
        dropped toast; here it costs the message itself.

        This rail needs the flag more than its sibling does: every other drain is spawned from a
        post_event, and the host interrupts in-flight turns before ``close``. A bus event
        is not a post_event, so nothing upstream holds it back — which is why deferring
        cancel-at-teardown for drains ALREADY in flight is sound: with both hops guarded, no drain
        can be *born* during teardown, restoring the pre-existing invariant. (The in-flight-drain
        pop-loss window is older and shared with post_event drains; its real fix is persist-at-submit —
        SOFT-1522/1643.)
        """
        self._closed.set()

    def __call__(self, event: WakeFinishedEvent) -> None:
        # Hop 1, on the topic's drain thread: cheap rejection of anything arriving after close.
        if self._closed.is_set():
            return
        # Positional args rather than a closure over the event, mirroring IdleNotify's marshal:
        # the queued handle then pins only the session id, not the whole event. marshal_to_loop
        # carries the loop.is_closed() guard + the closed-between-check-and-call except, so
        # shutdown is a quiet no-op rather than a log flood.
        marshal_to_loop(self._loop, self._spawn_if_open, event.session_id)

    def _spawn_if_open(self, session_id: str) -> None:
        """Hop 2, ON the loop. Re-reads the flag one ``call_soon_threadsafe`` hop later.

        ★ **Insight — checking only hop 1 guards the wrong instant.** Teardown routinely lands
        *inside* the hop: ``__call__`` reads the flag as False and queues this callback, and only
        then does ``SessionHost.close`` set the flag and unsubscribe. That step has no
        awaits, so the loop has not run this callback yet — but the loop keeps ticking
        until it is stopped, and it executes on one of those ticks. A
        caller-thread-only flag lets exactly that straggler through to the destructive
        ``pop_pending_seed`` the flag exists to prevent. Same primitive, one hop later.
        """
        if self._closed.is_set():
            return
        _spawn_drain_if_idle(self._host, session_id)


class SessionHost:
    """The desktop's in-process session host over one gateway. See the module docstring."""

    def __init__(
        self,
        gateway: Gateway,
        config: ScigentConfig,
        publisher: FramePublisher,
        *,
        caller: str = "local",
    ) -> None:
        self.gateway = gateway
        self.config = config
        self.publisher = publisher
        self.caller = caller
        #: The loop that owns publishing; captured by :meth:`start`.
        self.loop: asyncio.AbstractEventLoop | None = None
        # SOFT-2268: the in-flight turn-END drain task per session (at most one — single-flight).
        # Holds a strong ref so a detached task isn't GC'd mid-run, AND doubles as the single-flight
        # guard. Each task retires its own entry via an `add_done_callback` pop. Loop-confined.
        self._drain_tasks: dict[str, asyncio.Task] = {}
        # SOFT-2849: the DEFERRED session-close task per session (at most one — single-flight). An
        # entry appears only when an interrupted turn outlived `stop_session`'s bounded wait and the
        # close was handed off to finish out of band. Loop-confined.
        self._close_tasks: dict[str, asyncio.Task] = {}
        self._child_streams: ChildStreams | None = None
        self._rails: contextlib.ExitStack | None = None
        self._lifecycle_lock = threading.Lock()

    # ------------------------------------------------------------------ plumbing
    def state_db(self) -> StateDB:
        """The process-wide ``StateDB`` (``get_state_db(config)``) — never a gateway reach-in, so a
        host over a ``Gateway``-protocol fake still works."""
        return get_state_db(self.config)

    def _assert_owned(self, session_id: str) -> None:
        """Refuse a session that does not exist or is not owned by :attr:`caller`.

        One refusal for both cases (:class:`SessionNotOwned`), so a caller cannot probe which
        session ids exist.
        """
        owner = self.gateway.session_owner(session_id)
        if owner is None or owner != self.caller:
            raise SessionNotOwned(session_id)

    def _caller_user_id_int(self, state_db: StateDB, session_id: str) -> int:
        """The caller's integer ``users.id``. Read-only (``get_user_id``, never a mint): a caller with
        no user row owns no session."""
        user_id_int = state_db.get_user_id(self.caller)
        if user_id_int is None:
            raise SessionNotOwned(session_id, "user_not_found")
        return user_id_int

    def _is_delegating_child(self, session_id: str) -> bool:
        """Is a delegated run live on this session right now?

        Presence in the child-stream registry. A delegate holds no gateway lock (it runs outside
        ``lock_for``), so ``is_running`` is meaningless for one.
        """
        streams = self._child_streams
        return bool(streams is not None and streams.is_streaming(session_id))

    def is_child_streaming(self, session_id: str) -> bool:
        """Whether ``session_id`` is a delegated child currently streaming (SOFT-3017)."""
        return self._is_delegating_child(session_id)

    def _attachments_for_rows(self, rows: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
        """Bulk-fetch persisted attachment blocks (SOFT-2140 A2) for a page's user rows, for
        ``messages_to_items`` to merge in. One empty-list-guarded query per page."""
        user_row_ids = [row["id"] for row in rows if row.get("role") == "user"]
        return self.state_db().get_message_content_blocks(user_row_ids)

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        """Arm the app-lifetime rails on the RUNNING loop (which becomes :attr:`loop`).

        * ``IdleNotify`` on ``CHILD_FINISHED`` + ``REVIEW_ESCALATED`` (SOFT-2269 / SOFT-2518): a
          background child that finishes while the user sits idle surfaces as a notification.
        * :class:`WakeDrainSubscriber` on ``WAKE_FINISHED`` (SOFT-2544): drains a message a wake
          stranded.
        * ``WakeStream`` as the gateway's wake-stream hook (SOFT-3071), ``getattr``-gated because the
          ``Gateway`` protocol does not carry ``set_wake_stream_hook``.
        * ``child_streams`` (SOFT-3017): a delegated child streams to its OWN session for as long as
          the CHILD lives — host-scoped, because a background delegation outlives its host turn.

        ``async_=True`` on every bus subscription is required, not stylistic: the marshaled publish
        must not run inline on the delivery thread. Idempotent.
        """
        with self._lifecycle_lock:
            if self._rails is not None:
                return
            self._rails = stack = contextlib.ExitStack()
        loop = asyncio.get_running_loop()
        self.loop = loop
        gateway = self.gateway
        try:
            notifier = IdleNotify(hub=self.publisher, loop=loop, state_db=_LazyStateDB(self.config))  # type: ignore[arg-type]
            drain_waker = WakeDrainSubscriber(self, loop)
            wake_stream = WakeStream(hub=self.publisher, loop=loop, gateway=gateway)
            set_hook = getattr(gateway, "set_wake_stream_hook", None)

            # Teardown runs in REVERSE registration order. Registered first, so it runs LAST: the
            # flags are set (so no straggler acts) and the hook is detached before the
            # subscriptions go.
            def _unsubscribe() -> None:
                CHILD_FINISHED.unsubscribe(notifier.on_child)
                REVIEW_ESCALATED.unsubscribe(notifier.on_review_escalation)
                WAKE_FINISHED.unsubscribe(drain_waker)

            stack.callback(_unsubscribe)

            def _fence() -> None:
                notifier.close()  # BEFORE unsubscribe — see IdleNotify.close()
                drain_waker.close()  # BEFORE unsubscribe, and for a sharper reason — see its close()
                # SOFT-3071: fence in-flight wake emitters FIRST, then detach the hook. Reversed, a
                # delivery thread already inside `begin` would build an emitter that nothing fences.
                wake_stream.close()
                if set_hook is not None:
                    set_hook(None)

            stack.callback(_fence)
            if set_hook is not None:
                set_hook(wake_stream)
            CHILD_FINISHED.subscribe(notifier.on_child, async_=True)
            REVIEW_ESCALATED.subscribe(notifier.on_review_escalation, async_=True)
            WAKE_FINISHED.subscribe(drain_waker, async_=True)
            self._child_streams = stack.enter_context(child_streams(self.publisher, loop))
            logger.info("session-host rails armed (notify: CHILD_FINISHED + REVIEW_ESCALATED; drain: WAKE_FINISHED)")
        except BaseException:
            self._child_streams = None
            with self._lifecycle_lock:
                self._rails = None
            stack.close()
            raise

    async def close(self) -> None:
        """Disarm every rail :meth:`start` armed, in reverse order. Idempotent.

        In-flight drain and close tasks are deliberately NOT cancelled: a close task is
        mid-extract, and cancelling it would abandon exactly the extraction it exists to preserve
        (SOFT-2266). The loop's own shutdown decides their fate.
        """
        with self._lifecycle_lock:
            stack, self._rails = self._rails, None
        if stack is None:
            return
        try:
            stack.close()
        finally:
            self._child_streams = None

    # ------------------------------------------------------------------ sessions (SYNC)
    def list_sessions(self, *, limit: int = 50, include_archived: bool = False) -> dict:
        """The caller's sessions, newest first: ``{"object": "list", "data": [SessionListItem], ...}``.

        ``has_more`` is always False: cursor paging of the list needs a ``recent_sessions`` cursor
        (a gateway follow-up)."""
        limit = max(1, min(int(limit), 200))
        data = _recent_session_items(
            self.gateway,
            limit=limit,
            include_archived=include_archived,
            caller_user_id=self.caller,
            is_delegating=self._is_delegating_child,
        )
        return _page_envelope(data)

    def create_session(self, body: SessionCreateRequest | None = None) -> dict:
        """Mint a session for the caller with optional runtime controls, root persona and active
        directory (required for a code-dev persona); ``{"id": sid}``."""
        from scigent.code_dev.integration import ActiveDirError

        initial_runtime_controls: RuntimeControlsInitial | None = None
        if body is not None and body.runtime_controls is not None:
            try:
                initial_runtime_controls = validate_initial_runtime_controls(body.runtime_controls.model_dump())
            except RuntimeControlError as exc:
                raise HostRefused("invalid", f"Invalid runtime controls: {exc}") from exc
        persona = body.persona if body is not None else None
        if persona is not None and not _is_root_persona(persona):
            raise HostRefused("invalid", f"{persona!r} cannot start a session.", "persona_not_root_selectable")
        ctx = GatewayContext(
            user_id=self.caller,
            initial_runtime_controls=initial_runtime_controls,
            active_agent_id=persona,
            active_dir=body.active_dir if body is not None else None,
        )
        try:
            sid = self.gateway.new_session(ctx=ctx)
        except ActiveDirError as exc:
            raise HostRefused("invalid", str(exc), exc.code) from exc
        return {"id": sid}

    def set_active_dir(self, session_id: str, body: SetActiveDirRequest) -> dict:
        """Set a root session's active directory (refused on a child or mid-turn); ``{"id", "active_dir"}``."""
        from scigent.code_dev.integration import ActiveDirError

        row = self._owned_row(session_id)
        if _is_machine_driven(row):
            raise HostRefused("conflict", _MACHINE_DRIVEN_409)
        if self.gateway.is_running(session_id) or self.gateway.has_active_ingress(session_id):
            raise HostRefused("busy", "The directory can be changed once the current turn ends.")
        try:
            logical = self.gateway.set_active_dir(session_id, body.active_dir)  # type: ignore[attr-defined]
        except SessionBusyError as exc:
            raise HostRefused("busy", "The directory can be changed once the current turn ends.") from exc
        except ActiveDirError as exc:
            raise HostRefused("invalid", str(exc), exc.code) from exc
        return {"id": session_id, "active_dir": logical}

    def update_session(self, session_id: str, body: UpdateSessionRequest) -> dict:
        """Rename, archive/restore, and/or file a session into a different owned project.

        All fields are optional and independent. The response always echoes the session's CURRENT
        project, title and archive marker (absent fields are read back, not guessed). Refused on a
        MACHINE-DRIVEN session (SOFT-3070's allowlist).
        """
        self._assert_owned(session_id)
        state_db = self.state_db()
        gateway = self.gateway

        # SOFT-3070: MOVE re-homes the row's whole delegate SUBTREE, so moving a CHILD would split a
        # tree across two projects; filing a tree is the PARENT's update, which carries its children.
        if _is_machine_driven(state_db.get_session(session_id)):
            raise HostRefused("conflict", _MACHINE_DRIVEN_409)

        user_id_int = self._caller_user_id_int(state_db, session_id)
        if body.project_id is not None or body.archived is not None:
            # SOFT-2993: the DB write alone left a LIVE agent on the OLD partition (its
            # profile.project_id_int is resolved at construction). The row write and the live
            # repoint happen in ONE critical section under the turn locks, taken NON-BLOCKING: a busy
            # session is refused rather than split across two partitions.
            #
            # LOCK THE WHOLE TREE BEFORE WRITING ANYTHING. The durable move covers the session's
            # delegate subtree, so the quiescence precondition covers it too: turn-driven work is
            # excluded by each member's turn lock, and an already-running background delegate that
            # holds no turn lock is excluded by the in-flight registry check INSIDE those locks.
            try:
                with contextlib.ExitStack() as locks:
                    # Target lifecycle first: a DELETE of the target must either observe this
                    # completed move or finish before any durable move can start.
                    if body.project_id is not None:
                        locks.enter_context(gateway.lock_project_lifecycle(body.project_id))
                    members = state_db.delegate_tree_ids(session_id, user_id_int)
                    locks.enter_context(gateway.lock_sessions(members or [session_id]))
                    if has_in_flight_run(members or [session_id]):
                        raise SessionBusyError(session_id)
                    if body.project_id is not None:
                        moved = state_db.move_session_to_project(session_id, body.project_id, user_id_int)
                        if moved is None:
                            raise HostRefused("not_found", "That project no longer exists.", "project_not_found")
                        try:
                            # IDENTITY, not label: `moved["project_name"]` is the target's immutable
                            # `projects.name`, which keys the write policy and memory snapshot.
                            gateway.repoint_project(
                                moved["moved"],
                                project_id=moved["project_name"],
                                project_id_int=body.project_id,
                            )
                        except BaseException:
                            # The row write is already committed, so undoing it takes another write —
                            # restoring each row's OWN prior project (a descendant may have been filed
                            # elsewhere). repoint_project plans every agent before assigning any, so
                            # after this the live agents and the rows are BOTH back on the old project.
                            state_db.restore_session_projects(moved["previous"], user_id_int)
                            raise
                    # Archive is host-row-only and stays inside the same tree locks so no turn starts
                    # between the quiescence verdict and this marker write.
                    if body.archived is not None:
                        if state_db.set_session_archived(session_id, body.archived, user_id_int) is None:
                            raise SessionNotOwned(session_id, "forbidden")
            except SessionBusyError:
                raise HostRefused(
                    "busy", "This session is busy; wait for it to finish and try again.", "session_busy"
                ) from None
        if body.title is not None:
            if state_db.rename_session(session_id, body.title, user_id_int) is None:
                raise SessionNotOwned(session_id, "forbidden")
        row = state_db.get_session(session_id) or {}
        project = state_db.get_project(row.get("project_id"), user_id_int) or {}
        return SessionUpdateResponse(
            id=session_id,
            archived=bool(row.get("archived", False)),
            object="session.moved" if body.project_id is not None else "session.updated",
            project_id=project.get("id") or row.get("project_id") or 0,
            # DISPLAY: the project's LABEL, matching SessionListItem.project_name.
            project_name=project.get("display_name") or "",
            title=row.get("title"),
            updated_at=started_at_to_epoch(row.get("started_at")),
        ).model_dump()

    def list_items(
        self,
        session_id: str,
        *,
        limit: int = 50,
        order: str = "desc",
        after: str | None = None,
        around: str | None = None,
        window: int = 40,
    ) -> dict:
        """Cursor-paginated transcript. ``order`` is ``asc`` (oldest-first) or ``desc``
        (newest-first, default); ``after`` is the previous page's ``last_id`` and ``limit`` is capped
        at 200.

        ``around="msg_8123"`` returns the window CONTAINING that message plus context, with two
        extra keys, ``has_more_older`` / ``has_more_newer``, since a window opened in the middle has
        two open ends. ``has_more`` keeps its usual meaning, "another page in the direction
        ``order`` travels".
        """
        self._assert_owned(session_id)
        gateway = self.gateway
        limit = max(1, min(int(limit), 200))
        newest_first = order == "desc"
        extra: dict[str, Any] = {}

        def read_page(
            page_limit: int, cursor: int | None, direction: Literal["asc", "desc"]
        ) -> tuple[list[dict[str, Any]], bool]:
            page = gateway.transcript(session_id, limit=page_limit, order=direction, after=cursor)
            return page.rows, page.has_more

        if around is not None:
            rows, more_older, more_newer = _transcript_window_around(read_page, around, window)  # type: ignore[arg-type]
            rows, more_older, more_newer = _fill_projected_transcript_window(
                read_page,  # type: ignore[arg-type]
                lambda page_rows, direction: messages_to_items(
                    page_rows,
                    attachments=self._attachments_for_rows(page_rows),
                    order=direction,
                ),
                rows,
                more_older,
                more_newer,
                limit=max(1, min(window, 200)),
            )
            if newest_first:
                rows = list(reversed(rows))
            has_more = more_older if newest_first else more_newer
            extra = {"has_more_older": more_older, "has_more_newer": more_newer}
            # Projected in the order the window was reversed INTO, because a one-row page has no ids
            # to infer its direction from.
            items = messages_to_items(rows, attachments=self._attachments_for_rows(rows), order=order)
        else:
            page_order: Literal["asc", "desc"] = "desc" if newest_first else "asc"
            items, has_more = _projected_transcript_cursor_page(
                read_page,
                lambda page_rows: messages_to_items(
                    page_rows,
                    attachments=self._attachments_for_rows(page_rows),
                    order=page_order,
                ),
                limit=limit,
                after=cursor_to_row_id(after),
                order=page_order,
            )
        return _page_envelope(items, has_more=has_more, serialize=lambda i: i.to_api_dict()) | extra

    # ------------------------------------------------------------------ runtime controls (SYNC)
    def _owned_row(self, session_id: str) -> dict[str, Any]:
        self._assert_owned(session_id)
        row = self.state_db().get_session(session_id)
        if row is None:
            # Ownership has already collapsed missing/not-owned; keep that invariant if the row
            # disappears between the two reads.
            raise SessionNotOwned(session_id, "session_not_owned")
        return row

    def runtime_controls_view(self, session_id: str) -> dict:
        """The session's stored + effective runtime controls (``RuntimeControlsView`` dump)."""
        return _runtime_controls_view(self._owned_row(session_id), self.config).model_dump()

    def runtime_controls_editable(self, session_id: str) -> bool:
        """Whether this session's runtime controls may be changed (a human-driven, active
        ``scigent_host`` session whose worker provider offers a model choice)."""
        return _runtime_controls_visible(self._owned_row(session_id), self.config)

    def update_runtime_controls(self, session_id: str, body: RuntimeControlsPatch) -> dict:
        """Persist selections for the next host turn or specialist dispatch."""
        row = self._owned_row(session_id)
        if _is_machine_driven(row) or not _is_root_persona(row.get("active_agent_id")):
            raise HostRefused(
                "conflict",
                "Model settings can only be changed on a root session.",
                "scigent_host_session_required",
            )
        if not worker_models(self.config):
            raise HostRefused(
                "conflict",
                "The model provider offers no model choice.",
                "runtime_controls_unsupported_by_provider",
            )
        update = RuntimeControlsUpdate(**{field: getattr(body, field) for field in body.model_fields_set})
        committed = self.state_db().update_session_runtime_controls(session_id, update)
        if committed is None:
            raise SessionNotOwned(session_id, "session_not_owned")
        return _runtime_controls_view(committed, self.config).model_dump()

    def visible_skills(self) -> list[dict]:
        """The slash-invocable skills: ``[{"name": str, "description": str}]``."""
        return [s.model_dump() for s in _visible_skill_summaries(self.config)]

    # ------------------------------------------------------------------ events (ASYNC)
    async def post_event(self, session_id: str, ev: EventRequest) -> dict:
        """Dispatch one session event. Accepts exactly six types; anything else is
        ``HostRefused("invalid")`` naming the type (SOFT-2848).

        * ``message`` — run a turn (or queue into a running one).
        * ``slash_command`` — ``{kind: "skill", name, arguments}``, reconstituted into the
          ``/name args`` TEXT of a normal message turn: SCIGENT resolves slash commands in the
          KERNEL, against the session's real per-session skill scope.
        * ``interrupt`` — cancel the in-flight turn, keep the session.
        * ``leave`` / ``checkpoint`` — durability flush (SOFT-2825 / SOFT-2824).
        * ``stop_session`` — interrupt the turn, WAIT for it to unwind, then end the live session
          WITHOUT deleting its conversation (SOFT-2849 + SOFT-2848).

        EVERY one of those six is refused on a MACHINE-DRIVEN session (SOFT-3070): all six either
        inject input the parent never contracted for or race the child's own writer, and the
        human's escape hatch is the PARENT session's control verbs, which cancel the tree.

        ``compact`` is deliberately NOT handled (SOFT-2864): forcing the kernel's compaction below
        its threshold was measured to be destructive.
        """
        self._assert_owned(session_id)
        gateway = self.gateway

        # SOFT-3070: a MACHINE-DRIVEN session accepts NO client event at all — ahead of the dispatch
        # rather than per-verb, so a seventh verb added later is closed on a child by construction.
        # After the ownership check: a non-owner gets the same refusal as for any session.
        if _is_machine_driven(self.state_db().get_session(session_id)):
            raise HostRefused("conflict", _MACHINE_DRIVEN_409)

        async def _run_message_turn(text: str, *, load_only: bool = False) -> dict:
            """The message-turn path, shared verbatim by ``message`` and ``slash_command`` (SOFT-2848),
            so a slash command gets the IDENTICAL busy-mode routing, drain-spawn and frame lifecycle."""
            # A busy/draining consumer snapshot precedes every acceptance side effect.
            consumer_exists = gateway.is_running(session_id) or session_id in self._drain_tasks
            if load_only and consumer_exists:
                raise HostRefused(
                    "busy",
                    "Brainstorm cannot be enabled while Scigent is working; wait for the current response and retry",
                )

            admission = None
            # A cancellation (client disconnect) can land while the off-loop admit is still running:
            # a raw asyncio cancel is delivered at the await even though the thread goes on to admit
            # the text. Whichever side finishes second — the admit thread or the ``except`` below —
            # hands the orphaned admission on, exactly once, on the loop (``_abandon_admission``).
            loop = asyncio.get_running_loop()
            admit_lock = threading.Lock()
            admit_state: dict[str, Any] = {"result": None, "cancelled": False}

            def _admit() -> Any:
                result = gateway.admit_message(session_id, text, consumer_exists=consumer_exists)
                with admit_lock:
                    admit_state["result"] = result
                    orphaned = admit_state["cancelled"]
                if orphaned:
                    marshal_to_loop(loop, _abandon_admission, self, session_id, text, result)
                return result

            try:
                if not load_only:
                    admission = await anyio.to_thread.run_sync(_admit)
                    if admission.disposition == "duplicate":
                        duplicate: dict[str, Any] = {
                            "queued": True,
                            "deduped": True,
                            "reason": "duplicate_unanswered",
                        }
                        if admission.duplicate_of_item_id is not None:
                            duplicate["duplicate_of_item_id"] = f"msg_{admission.duplicate_of_item_id}"
                        return duplicate

                # SOFT-2824: seed only after the message has been accepted (queued or fresh); duplicate
                # retries do not rename a session.
                if not load_only and (seeded_title := synthesize_session_title(text)) is not None:
                    try:
                        await anyio.to_thread.run_sync(gateway.seed_session_title, session_id, seeded_title)
                    except Exception:
                        logger.warning("session-title seed failed for session %s", session_id, exc_info=True)
            except BaseException:
                with admit_lock:
                    admit_state["cancelled"] = True
                    orphan = admit_state["result"]
                if orphan is not None:
                    _abandon_admission(self, session_id, text, orphan)
                raise

            if admission is not None and admission.disposition == "queued":
                # GW-1: ``consumer_exists`` was snapshotted before the off-loop admit, so the turn or
                # drain it saw may have settled in between, leaving this input with no consumer.
                # Back on the loop, re-derive the guards and spawn the single-flight drain if idle.
                _spawn_drain_if_idle(self, session_id)
                return {"queued": True}

            runner = _TurnRunner(
                host=self,
                session_id=session_id,
                lifecycle_token=(admission.lifecycle_token if admission is not None else None),
            )
            # Turn 1 on this coroutine (runs on success AND failure — run_one swallows Exception).
            # Spawn the drain in a `finally` so a turn-1 CANCELLATION still delivers a mid-turn
            # message instead of stranding it. The drain task is detached (SOFT-2268).
            try:
                await runner.run_one(text, load_only=load_only)
            finally:
                runner.maybe_spawn_drain()
            return {"queued": True}

        if ev.type == "interrupt":
            # SOFT-3071 #3: report what actually happened — `signalled` is whether anything was
            # signalled; `queued` stays for compatibility. OFF THE LOOP (SOFT-3152): interrupt now
            # aborts in-flight IO and writes the durable stop marker for every live descendant.
            signalled = await anyio.to_thread.run_sync(gateway.interrupt, session_id)
            return {"queued": True, "signalled": bool(signalled)}

        if ev.type in ("leave", "checkpoint"):
            # TWO triggers, ONE flush through the `leave_session` seam: "leave" (SOFT-2825) — the
            # client is done with this session; "checkpoint" (SOFT-2824) — the user looked away from
            # a session that stays open. Best-effort and idempotent; a session whose turn is still in
            # flight is skipped (SOFT-1833) and re-flushed at its next idle-leave or close.
            gateway.leave_session(session_id)
            return {"queued": True}

        if ev.type == "message":
            return await _run_message_turn(extract_user_text(ev.content, ev.data))

        if ev.type == "slash_command":
            data = ev.data or {}
            kind = str(data.get("kind") or "skill")
            if kind != "skill":
                raise HostRefused(
                    "invalid", f"slash_command kind must be 'skill' (got {kind!r}); commands are runner-local"
                )
            # `lstrip("/")` strips EVERY leading slash; exactly one is re-prefixed below.
            name = str(data.get("name") or "").strip().lstrip("/").strip()
            if not name:
                raise HostRefused("invalid", "slash_command requires a non-empty 'name'")
            # Validate the SHAPE against the kernel's own slash grammar, so a token that provably
            # cannot resolve is refused instead of silently running as an ordinary chat turn.
            parsed = SLASH_PATTERN.match(f"/{name}")
            if parsed is None or parsed.group(1) != name:
                raise HostRefused("invalid", f"slash_command name {name!r} is not a valid skill token")
            args = str(data.get("arguments") or "").strip()
            has_load_only = "load_only" in data
            load_only = data.get("load_only") is True
            if has_load_only and not load_only:
                raise HostRefused("invalid", "slash_command load_only must be exactly true")
            if load_only and (name != "brainstorm" or args):
                raise HostRefused("invalid", "slash_command load_only is supported only for argument-free brainstorm")
            # Not refused when `name` is out of scope: skill visibility is per-session runtime state,
            # so only the kernel can adjudicate it (an unresolvable token reaches the worker as prose).
            return await _run_message_turn(f"/{name} {args}".strip(), load_only=load_only)

        if ev.type == "stop_session":
            # SOFT-2849: session teardown — the memory extract plus the `sessions` ended stamp.
            # Routed through `gateway.stop_session`, NOT `close_session` (SOFT-2848): `stop_session`
            # interrupts, WAITS for the turn to release the per-session lock (proof it unwound), then
            # closes under that lock with `blocking=True`.
            #
            # `force` (`is True`, never truthiness) is the NO-GRACE escalation: it waits for nothing
            # and runs no extract, so it bypasses the wait/handoff apparatus wholesale.
            if (ev.data or {}).get("force") is True:
                # A pending graceful handoff would otherwise close a freshly resumed agent later.
                pending_close = self._close_tasks.pop(session_id, None)
                if pending_close is not None:
                    pending_close.cancel()
                stopped = await anyio.to_thread.run_sync(lambda: gateway.stop_session(session_id, force=True))
                response: dict[str, Any] = {"queued": True, "stopped": stopped, "forced": True}
                if not stopped:
                    response["reason"] = "end_session_failed"
                return response

            lifecycle_token = await anyio.to_thread.run_sync(gateway.capture_lifecycle_token, session_id)
            stopped = await anyio.to_thread.run_sync(
                lambda: gateway.stop_session(
                    session_id,
                    wait_timeout=_STOP_WAIT_SECONDS,
                    lifecycle_token=lifecycle_token,
                )
            )
            if stopped:
                return {"queued": True, "stopped": True}
            if not gateway.is_lifecycle_token_current(lifecycle_token):
                return {"queued": False, "stopped": False, "reason": "superseded_by_force"}
            # The turn outlived the bounded wait. The interrupt is latched, so hand the close off to
            # a detached task that keeps waiting and finishes the job (SOFT-2266). Single-flight per
            # session; no `await` between check and spawn, so it is atomic on the loop.
            if session_id not in self._close_tasks:

                async def _finish_stop() -> None:
                    try:
                        await anyio.to_thread.run_sync(
                            lambda: gateway.stop_session(
                                session_id,
                                wait_timeout=_STOP_HANDOFF_WAIT_SECONDS,
                                lifecycle_token=lifecycle_token,
                            )
                        )
                    except Exception:  # noqa: BLE001 — detached task: nobody retrieves the result
                        logger.exception("session stop failed for session %s", session_id)

                close_task = asyncio.create_task(_finish_stop())
                self._close_tasks[session_id] = close_task
                close_task.add_done_callback(lambda _t: self._close_tasks.pop(session_id, None))
            # Accepted but not yet stopped: reporting `stopped: true` here would be a lie.
            return {"queued": False, "stopped": False, "reason": "interrupt_pending"}

        raise HostRefused(
            "invalid",
            f"unsupported event type {ev.type!r}; expected one of: message, slash_command, interrupt, leave, checkpoint, stop_session",
        )

    # ------------------------------------------------------------------ projects
    def _caller_user_id_for_projects(self, state_db: StateDB) -> int:
        """The caller's ``users.id`` for a project call; a caller with no user row has no projects."""
        user_id_int = state_db.get_user_id(self.caller)
        if user_id_int is None:
            raise HostRefused("not_found", "That project no longer exists.", "user_not_found")
        return user_id_int

    def list_projects(self) -> dict:
        """The caller's projects, oldest first: ``{"data": [{id, name, display_name, is_default}],
        "default_id": int | None}``. ``name`` is the immutable IDENTITY, ``display_name`` the label."""
        state_db = self.state_db()
        user_id_int = state_db.get_user_id(self.caller)
        if user_id_int is None:
            return {"data": [], "default_id": None}
        default = state_db.default_project(user_id_int)
        default_id = int(default["id"]) if default is not None else None
        rows = [{**row, "is_default": row["id"] == default_id} for row in state_db.list_projects(user_id_int)]
        return {"data": rows, "default_id": default_id}

    # Manual rail order (display-only sort keys). The reorder RULE (which keys to write) is the
    # facade's (``contracts.manual_order_keys``); the host only reads and writes keys, scoped to the
    # caller. No turn or lifecycle lock: a sort key changes no partition and no running work.
    def session_sort_keys(self, session_ids: list[str]) -> dict[str, float | None]:
        """``{session id: sort_key}`` for the caller's sessions among ``session_ids`` (others are
        absent). A caller with no user row owns nothing: ``{}``."""
        state_db = self.state_db()
        user_id_int = state_db.get_user_id(self.caller)
        if user_id_int is None:
            return {}
        return state_db.session_sort_keys(list(session_ids), user_id_int)

    def project_session_sort_keys(self, project_id: int) -> list[tuple[str, float | None]]:
        """``[(session id, sort_key)]`` for EVERY session the caller owns in ``project_id`` (archived
        and old ones included), placed ones by ascending key: the whole bucket a reorder renumbers.
        A project the caller does not own, or a caller with no user row, reads as empty."""
        state_db = self.state_db()
        user_id_int = state_db.get_user_id(self.caller)
        if user_id_int is None:
            return []
        return state_db.project_session_sort_keys(int(project_id), user_id_int)

    def set_session_sort_keys(self, keys: dict[str, float | None]) -> dict:
        """Write the caller's session sort keys (None clears one). ``{"updated": n}``; a session the
        caller does not own is skipped."""
        state_db = self.state_db()
        user_id_int = state_db.get_user_id(self.caller)
        if user_id_int is None:
            return {"updated": 0}
        return {"updated": state_db.set_session_sort_keys(dict(keys), user_id_int)}

    def set_project_sort_keys(self, keys: dict[int, float | None]) -> dict:
        """Write the caller's project sort keys (None clears one). ``{"updated": n}``; a project the
        caller does not own is skipped, and a caller with no user row owns nothing (``0``), like
        :meth:`set_session_sort_keys`."""
        state_db = self.state_db()
        user_id_int = state_db.get_user_id(self.caller)
        if user_id_int is None:
            return {"updated": 0}
        return {"updated": state_db.set_project_sort_keys({int(k): v for k, v in keys.items()}, user_id_int)}

    def create_project(self, name: str) -> dict:
        """Create a project LABELLED ``name`` (``StateDB.create_project`` mints the identity).
        Returns ``{id, name, display_name, is_default: False}``; a duplicate label is a conflict."""
        from scigent.state.db import ProjectNameConflictError

        state_db = self.state_db()
        user_id_int = state_db.get_user_id(self.caller)
        if user_id_int is None:
            # The local user row (and its default project) is minted with the first session; a read
            # path must never mint it (``get_user_id``'s contract), so refuse until then.
            raise HostRefused("invalid", "Start a session before creating a project.", "user_not_found")
        try:
            row = state_db.create_project(user_id_int, name)
        except ProjectNameConflictError as exc:
            raise HostRefused(
                "conflict", f"A project named \u201c{exc.name}\u201d already exists.", "project_name_conflict"
            ) from None
        return {**row, "is_default": False}

    def rename_project(self, project_id: int, name: str) -> dict:
        """Relabel an owned project (``display_name`` only; the identity never changes, so no live
        agent is repointed). Conflict on a duplicate label or the default project; not_found if absent."""
        from scigent.state.db import DefaultProjectRenameError, ProjectNameConflictError

        state_db = self.state_db()
        user_id_int = self._caller_user_id_for_projects(state_db)
        try:
            row = state_db.rename_project(int(project_id), user_id_int, name)
        except ProjectNameConflictError as exc:
            raise HostRefused(
                "conflict", f"A project named \u201c{exc.name}\u201d already exists.", "project_name_conflict"
            ) from None
        except DefaultProjectRenameError:
            raise HostRefused("conflict", "The default project cannot be renamed.", "default_project") from None
        if row is None:
            raise HostRefused("not_found", "That project no longer exists.", "project_not_found")
        return {**row, "is_default": False}

    def delete_project(self, project_id: int) -> dict:
        """Delete an owned, non-default project. Every session in it (and its project memory,
        findings and tool cache, per ``StateDB.delete_project``) moves to the default project;
        nothing is deleted. Returns ``{"moved": [session ids]}``.

        Same quiescence contract as :meth:`update_session`'s MOVE (SOFT-2993 / SOFT-3147): the
        project lifecycle lock first, then every member's turn lock NON-BLOCKING, then the in-flight
        registry check inside those locks, so a busy project is refused with NOTHING written.
        """
        from scigent.state.db import DefaultProjectDeletionError

        project_id = int(project_id)
        state_db = self.state_db()
        gateway = self.gateway
        user_id_int = self._caller_user_id_for_projects(state_db)
        # Cheap privacy pre-check before any lock: a busy refusal must never leak a foreign project.
        if state_db.get_project(project_id, user_id_int) is None:
            raise HostRefused("not_found", "That project no longer exists.", "project_not_found")
        # The repoint target, identified by the ``is_default`` FLAG (SOFT-2819), never the string.
        default = state_db.default_project(user_id_int)
        if default is None:
            raise HostRefused("conflict", "There is no default project to move these sessions to.", "no_default")
        # Refuse the default project HERE, before locking: its member set is every unfiled session,
        # so one busy session would otherwise turn "undeletable" into "busy".
        if int(default["id"]) == project_id:
            raise HostRefused("conflict", "The default project cannot be deleted.", "default_project_undeletable")
        try:
            with contextlib.ExitStack() as locks:
                # Lifecycle outermost and BEFORE the membership snapshot: a MOVE into this project
                # either finishes first or waits for this delete to commit.
                locks.enter_context(gateway.lock_project_lifecycle(project_id))
                members = state_db.session_ids_in_project(project_id, user_id_int)
                locks.enter_context(gateway.lock_sessions(members))
                # Turn locks exclude turn-driven work; the registry catches a background delegate
                # already running with no turn lock.
                busy = next((sid for sid in members if has_in_flight_run([sid])), None)
                if busy is not None:
                    raise SessionBusyError(busy)
                # REPOINT BEFORE DELETE (the opposite of the move): a delete cannot be undone, so the
                # only order with no bad window is to point live agents at ``default`` (which always
                # exists) first. IDENTITY, not label: ``default["name"]`` keys the write policy.
                gateway.repoint_project(members, project_id=default["name"], project_id_int=int(default["id"]))
                try:
                    deleted = state_db.delete_project(project_id, user_id_int)
                except DefaultProjectDeletionError:
                    raise HostRefused(
                        "conflict", "The default project cannot be deleted.", "default_project_undeletable"
                    ) from None
                if not deleted:
                    # A concurrent delete won; it reparented the same rows onto the same default.
                    raise HostRefused("not_found", "That project no longer exists.", "project_not_found")
                # Membership-free backstop for a filing path that skipped the lifecycle lock (normally 0).
                gateway.repoint_partition(project_id, project_id=default["name"], project_id_int=int(default["id"]))
        except SessionBusyError:
            raise HostRefused(
                "busy", "A session in this project is busy; wait for it to finish and try again.", "session_busy"
            ) from None
        return {"moved": list(members)}

    # Access contracts: user-only grants of read or read-write reach (``scigent.permissions.access``).
    def _owned_project_key(self, project_id: int) -> str:
        state_db = self.state_db()
        if state_db.get_project(int(project_id), self._caller_user_id_for_projects(state_db)) is None:
            raise HostRefused("not_found", "That project no longer exists.", "project_not_found")
        return str(int(project_id))

    @staticmethod
    def _grant_contract(scope: Literal["session", "project"], owner: str, path: str, write: bool) -> dict:
        from scigent.permissions.access import AccessError, resolver

        try:
            c = resolver().grant(scope, owner, path, write=bool(write), granted_by="user")
        except AccessError as exc:
            raise HostRefused("invalid", str(exc), exc.code) from exc
        return {"path": c.logical, "write": c.write, "granted_at": c.granted_at}

    def list_project_contracts(self, project_id: int) -> dict:
        """An owned project's access contracts: ``{"data": [{path, write, granted_at}]}``."""
        from scigent.permissions.access import resolver

        owner = self._owned_project_key(project_id)
        rows = resolver().contracts("project", owner)
        return {"data": [{"path": c.logical, "write": c.write, "granted_at": c.granted_at} for c in rows]}

    def grant_project_contract(self, project_id: int, path: str, *, write: bool = False) -> dict:
        """Grant every session of an owned project read (or read-write) reach over ``path``."""
        return self._grant_contract("project", self._owned_project_key(project_id), path, write)

    def revoke_project_contract(self, project_id: int, path: str) -> dict:
        """Drop one of an owned project's access contracts: ``{"revoked": bool}``."""
        from scigent.permissions.access import resolver

        return {"revoked": resolver().revoke("project", self._owned_project_key(project_id), path)}

    def grant_session_contract(self, session_id: str, path: str, *, write: bool = False) -> dict:
        """Grant an owned session read (or read-write) reach over ``path``, e.g. a file the user attached."""
        self._owned_row(session_id)
        return self._grant_contract("session", session_id, path, write)


__all__ = ["SessionHost", "WakeDrainSubscriber"]
