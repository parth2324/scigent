"""The session frame vocabulary and the transcript → conversation-item projection.

THE single owner of the live frame vocabulary (``EVT_*``): every emitter (``SessionHost``,
``turns.streaming_callbacks``, ``activity``, ``child_stream``, ``wake_stream``, ``idle_notify``,
``scigent.delegation.fanout_sink``) imports these names from here, and the Qt core's ``wire.py``
mirrors them under a parity test.

Outbound: persisted message rows + callback events → conversation items / frames.
Inbound: an events body → the user's plain text (``extract_user_text``)."""

from __future__ import annotations

import json
import math
import re
from typing import Any

from scigent.platforms.internal_tools import is_internal_mechanism_tool
from scigent.session_host.contract import ConversationItemModel

# SOFT-2569: the persisted-user-row decode moved to `scigent.state.transcript` so the kernel
# applies the SAME rule — the kernel cannot import a platform module, and two implementations of "what did the human type" that disagree is how a supervisor notice
# gets relabelled as the researcher's answer.
from scigent.state.transcript import content_to_text as _content_to_text
from scigent.state.transcript import (
    decode_block_list,
    human_text_from_stored_row,
    is_tool_result_row,
    is_turn_failure_row,
    parse_turn_failure,
    split_persisted_user_row,
    strip_skill_manuals,
)
from scigent.state.transcript import started_at_to_epoch as started_at_to_epoch

# Live frame event types. This is the ONE home for the frame vocabulary — the strings every
# consumer discriminates on. Every emitter (host.py post_event, turns.py streaming_callbacks,
# activity.py) imports from HERE, so a rename can't silently desync one site from another.
EVT_TEXT_DELTA = "response.output_text.delta"
EVT_ITEM_DONE = "response.output_item.done"
# Turn-lifecycle failure (design spec §4.2). Published when run_turn raises so an
# open /stream closes the turn out instead of hanging in perpetual "typing".
EVT_RESPONSE_FAILED = "response.failed"
# The rest of omnigent's live response lifecycle that post_event drives around a turn:
# consume the optimistic user bubble, open the response the deltas stream under, then
# close it. Named here so post_event and the frontend parser agree on the exact strings.
EVT_INPUT_CONSUMED = "session.input.consumed"
EVT_RESPONSE_CREATED = "response.created"
EVT_RESPONSE_COMPLETED = "response.completed"
EVT_USAGE = "session.usage"
# Two heartbeats, two jobs (mirror omnigent, SOFT-1873). SESSION = the idle/socket
# keepalive the /stream generator emits when its queue is quiet (keeps an
# idle-connection-reaping ingress from dropping the stream). RESPONSE = a per-turn
# liveness beat post_event publishes WHILE a turn is generating (tells the client the
# server is alive and the turn is in flight; a mid-turn gap = a dead transport or downed
# server — NOT a hung worker thread, since this beat is emitted by a loop task independent
# of the worker (a wedged worker still lets the loop beat) — recovered by a reconnect).
EVT_SESSION_HEARTBEAT = "session.heartbeat"
EVT_RESPONSE_HEARTBEAT = "response.heartbeat"
# SOFT-2841: the vendored "Working…" shimmer (chatStore.ts's `sessionStatus`) is driven
# ONLY by this event + the snapshot/list `status` field — never by response.*/deltas. Ported
# from omnigent's SessionStatusEvent shape (a flat `{status: ..., conversation_id: ...}`
# payload, no envelope): SCIGENT models only the two states its own turn lifecycle actually has
# ("waiting"/"launching" are omnigent's child-parking and native-terminal states respectively —
# SCIGENT's kernel has neither, so they're not emitted here; adding them later is additive, not a
# breaking change). `conversation_id` is REQUIRED on every publish, not decorative — the
# frontend's sse.ts parser silently drops the WHOLE frame (returns null, no error, no console
# warning) if it isn't a non-empty string, confirmed live in a headed browser: the first cut of
# this fix omitted it and the shimmer never lit despite the frame reaching the browser network
# tab — exactly the class of bug a test asserting only the raw payload's `status` key cannot
# catch on its own.
# `run_one` publishes "running" the moment a turn is ADMITTED (before run_turn_blocking is
# even invoked — not at first token, which is what left the indicator dead: nothing else on
# this stream exists until the first delta, 2-15s later per the SOFT-2841 investigation), and
# "idle"/"failed" as the LAST frame of the turn, after session.usage.
EVT_SESSION_STATUS = "session.status"
# The PHASE rail (companion to the status rail above, not a replacement): session.status says
# only *that* a turn is running; this says WHAT it is doing right now. Driven by the kernel's
# `Callbacks.on_status` channel — a phase-announcement seam the web platform previously dropped
# on the floor (the CLI has rendered it under its spinner since day one), which is why the web
# "Working…" shimmer sat label-less for the 2-15s before the first token. The only production
# emitter today is `kernel/compression.py` ("compressed", carrying
# original/compressed/tokens_before/tokens_after). The web boundary is label-AGNOSTIC: it forwards
# whatever the kernel says, so a future emitter needs no web change.
# Payload: ``{conversation_id, label, data}``.
#   - ``conversation_id`` — REQUIRED on every publish, same hard frontend contract as
#     EVT_SESSION_STATUS above: sse.ts drops the WHOLE frame (returns null, silently) without a
#     non-empty string here. SOFT-2841 already burned this once; do not "simplify" it away.
#   - ``label`` — the phase string, or ``None``. ``None`` is the CLEAR signal: the frontend drops
#     any displayed phase and falls back to the bare shimmer. A phase is transient and must never
#     outlive its turn, so ``run_one`` clears before the terminal status on success/failure; its
#     ``finally`` is the all-path backstop and performs the clear on cancellation.
#   - ``data`` — the emitter's own payload dict, forwarded VERBATIM on the wire (``{}`` when
#     absent). The frontend currently stores/renders only ``label`` and drops this payload; keeping
#     it in the transport preserves a future-useful contract without claiming a UI surface today.
# The REASONING rail (SOFT-3017). A turn's real shape is "X steps -> long pause -> Y steps", and
# that pause is extended thinking: 79 seconds of heartbeat-only stream on a reproduced live turn,
# rendering as nothing at all. These two frames are what the vendored frontend has ALWAYS parsed
# (`sse.ts` -> `blockStream.ts` opens a reasoning section and streams chunks into it -> `ReasoningView`
# renders a live "thinking" indicator that stays readable once complete) and the server never emitted.
#   - `started` opens the section; payload is `{}`. Emitted ONCE per section, or every chunk opens its
#     own block and one thought renders as N fragments. Streamed TEXT closes the section, so an
#     interleaved think -> speak -> think turn re-opens on the next thought.
#   - `delta` carries `{delta: <chunk>}` — the same shape as the text rail's, one thinking chunk.
# These two frames are the LIVE rail; RELOAD is served by the `reasoning` conversation item
# (SOFT-3071, :func:`_reasoning_items`), projected from the `messages.thinking` column that was
# already being written. The two differ in GRANULARITY and that is by design: live carries the
# section structure (`started` per section, deltas within it), while the column is the turn's flat
# thinking prose, so a reload rebuilds ONE closed reasoning entry per assistant row rather than
# replaying the sections. Redacted-only thinking still projects nothing — the kernel writes the
# column only `if response.thinking:`, so there is nothing to read.
# The reload item also carries the thought's measured DURATION, from `messages.thinking_duration_s`.
# The live rail publishes no duration and never has: the browser times the section itself, between
# `started` and whatever closes it. That is precisely why the number had to become durable — a
# reloaded page never streamed the section, so its clock measured nothing and the vendored trigger
# answered with a hardcoded "Thought for a few seconds" for a 79-second thought.
EVT_REASONING_STARTED = "response.reasoning.started"
EVT_REASONING_DELTA = "response.reasoning_text.delta"
EVT_SESSION_PHASE = "session.phase"
# Agents-panel live push (SOFT-1832 v2): a per-row delta so the tab updates within ~1s instead of
# waiting on its 15s poll. The frontend (sse.ts / chatStore applyChildSessionUpdated) patches the
# child-sessions cache in place from ``{conversation_id, child_session_id, child}``.
EVT_CHILD_SESSION_UPDATED = "session.child_session.updated"
# Session-lifetime notification (SOFT-2269): a live "something you were waiting for finished"
# nudge, published by the app-lifetime bus subscriber in idle_notify.py rather than by a turn.
# It is the ONLY frame on this stream that is not part of a turn's lifecycle, and it is
# deliberately NOT a rendering of the outcome — the durable narration row that inject_turn writes
# stays the single rendering. The frontend routes it to the notification store (toast + badge) and
# NEVER to the transcript; appending it would double-render against the folded narration.
# Payload: ``{conversation_id, kind, run_id, summary}`` — ``summary`` is server-authored and already
# states the outcome ("Run 100 finished — SUCCESS, 3 findings"). SOFT-2518 adds one OPTIONAL field,
# ``severity``, present ONLY on the ``kind="review_escalation"`` rail (a BLOCKING reviewer outcome
# from an unattended wake) so the frontend can style that toast distinctly; the job/child rails omit
# it and keep the original four-field shape.
EVT_NOTIFICATION = "session.notification"
# Permission elicitation (throttling plan §D). Published by the permission broker
# (``scigent.permissions.broker``, which mirrors these two names under a parity test because the core
# must not import a platform module) to the request's ROOT session (the host chat card) and to the
# requesting node (its subagent-tree badge). ``requested`` payload: ``{conversation_id, session_id,
# request_id, agent_id, tool_name, tool_input, category, chain (root..node), raised_at, deadline_at,
# routed_to ("user" | the deciding ancestor), status, user_only, scopes}``; ``resolved``:
# ``{conversation_id, session_id, request_id, status, scope, answered_by}``. Never a transcript item.
EVT_PERMISSION_REQUESTED = "session.permission.requested"
EVT_PERMISSION_RESOLVED = "session.permission.resolved"

# Prefix for conversation-item ids on the wire (``msg_<row id>``). messages_to_items
# writes it; cursor_to_row_id strips it — kept in one place so the two stay in sync.
_ITEM_ID_PREFIX = "msg_"

# Max chars in a first-message-seeded session title (SOFT-2824), matching upstream omnigent's
# ``synthesize_conversation_title`` limit — the sidebar's one-line budget. See
# :func:`synthesize_session_title`.
SESSION_TITLE_MAX_CHARS = 60

# Attachment marker lines the VENDORED composer injects into the message text for an @-mentioned
# workspace file (frontend ``composerMentions.mentionMarkerFor``: ``[Attached: <path>]``, or
# ``[Attached file: <path>]`` for codex) plus the unresolved-attachment marker. Dropped before
# titling so a session that opens with an @-mention is named after what the human TYPED and not
# after a file path (upstream's ``_ATTACHMENT_MARKER_RE``, entities/conversation.py). The composer's
# own docstring promises this stripping happens — keep the variants in sync with it.
_ATTACHMENT_MARKER_RE = re.compile(r"^(?:\[Attached(?: file)?: .+\]|\[Attachment [^\]]+ could not be loaded\])$")


def message_item_id(row_id: int) -> str:
    """The wire id for a persisted message row (``msg_<row id>``).

    The ONE source of the conversation-item id, shared by the reload projection
    (``_row_to_item``) and the live SSE frames the web adapter emits (the
    optimistic user bubble + the terminal message, SOFT-1865). Both paths MUST
    form the id the same way, or a reconnect re-hydration — which dedupes by
    item id — double-renders the live copy beside the reloaded one.
    """
    return f"{_ITEM_ID_PREFIX}{row_id}"


def response_group_id(anchor_row_id: int) -> str:
    """The wire id for the response *group* a turn's items share (``resp_row_<id>``).

    Anchored on the user message's row id (``messages_to_items`` opens a new group
    at each real user row). Shared by the reload projection and the live frames so
    a turn fuses into one bubble identically whether streamed or reloaded.
    """
    return f"resp_row_{anchor_row_id}"


def _event_content_parts(content: str | None, data: dict[str, Any] | None) -> Any:
    """Shared unwrap for :func:`extract_user_text`/:func:`extract_attachment_blocks`: the raw
    ``data.content`` value (a string, or a list of omnigent content-part dicts), or ``None`` when
    there's nothing to inspect — a flat legacy ``content`` string (the CLI path) bypasses ``data``
    entirely, and an absent ``data`` has no parts at all."""
    if content or not data:
        return None
    return data.get("content")


def extract_user_text(content: str | None, data: dict[str, Any] | None) -> str:
    """Pull the user's message text out of an events payload.

    The vendored omnigent frontend posts nested content parts —
    ``{data: {role: "user", content: [{type: "input_text", text}]}}`` — while
    the CLI/legacy callers post a flat ``{content: "..."}``. Accept both and
    always return a string (never ``None``) so the kernel never runs on a
    silent empty turn.
    """
    if content:
        return content
    parts = _event_content_parts(content, data)
    if isinstance(parts, str):
        return parts
    if isinstance(parts, list):
        return "".join(
            p["text"]
            for p in parts
            if isinstance(p, dict) and p.get("type") in ("input_text", "text") and isinstance(p.get("text"), str)
        )
    return ""


def extract_attachment_blocks(content: str | None, data: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Pull the ``input_file``/``input_image`` attachment blocks out of an events payload
    (SOFT-2140 A2) — the sibling of :func:`extract_user_text`, which pulls the TEXT out of the
    same nested ``data.content`` and drops these blocks entirely. A flat legacy ``content``
    string (the CLI path) never carries attachments, so it always yields ``[]``.
    """
    parts = _event_content_parts(content, data)
    if not isinstance(parts, list):
        return []
    return [p for p in parts if isinstance(p, dict) and p.get("type") in ("input_file", "input_image")]


def synthesize_session_title(text: str) -> str | None:
    """Derive a one-line session title from the user's FIRST message (SOFT-2824).

    Restores upstream omnigent's ``synthesize_conversation_title`` behaviour: a session gets a
    readable title the instant it starts, with no LLM call and no I/O — a pure collapse-and-truncate
    of what the human typed. It sits beside :func:`extract_user_text` because that is what feeds it.

    :data:`_ATTACHMENT_MARKER_RE` lines are dropped first, so an opening message that @-mentions a
    file is named after the question and not after the path the composer prepended. Whitespace
    (including newlines) then collapses to single spaces; a message with no usable text left at all
    — including one that was ONLY markers — yields ``None`` so the caller leaves the title NULL
    rather than writing an empty string. Longer text truncates to :data:`SESSION_TITLE_MAX_CHARS`,
    with the ellipsis appended ONLY when text was actually dropped so a title that happens to fit
    exactly is not mislabelled as truncated. The truncation is upstream's POSITIONAL cut verbatim
    (not a word-boundary cut) — this function's output is a vendored wire behaviour, and a fork
    delta here would silently rename the same message differently on the two codebases.
    """
    kept = [line for line in text.splitlines() if not _ATTACHMENT_MARKER_RE.match(line.strip())]
    collapsed = " ".join("\n".join(kept).split())
    if not collapsed:
        return None
    if len(collapsed) <= SESSION_TITLE_MAX_CHARS:
        return collapsed
    return collapsed[: max(0, SESSION_TITLE_MAX_CHARS - 1)].rstrip() + "…"


def cursor_to_row_id(cursor: str | None) -> int | None:
    """Translate an omnigent items cursor back to a message row id.

    The frontend echoes a page's ``last_id`` (an item id like ``msg_7``) as the
    ``after`` query param for the next page. Map it to the raw row id used for
    the DB-side comparison. Missing/malformed → ``None`` (start from the
    beginning) so a bad cursor degrades to page one rather than erroring.

    A split-notice item carries a suffix (``msg_7_notice``, SOFT-1892); the cursor only
    needs the numeric ROW id, which the notice and its residual user item share, so strip
    any suffix past the row-id digits. Without this, a page ending on a pure-wake notice item
    would ``int("7_notice")`` → raise → ``None`` → silently restart pagination at page one.
    """
    if not cursor:
        return None
    core = cursor.removeprefix(_ITEM_ID_PREFIX).split("_", 1)[0]
    try:
        return int(core)
    except ValueError:
        return None


#: The row's ``content`` as a block list (or ``None``) — owned by ``scigent.state.transcript``.
_decoded_blocks = decode_block_list


def _blocks_of_type(row: dict[str, Any], block_type: str) -> list[dict[str, Any]]:
    blocks = _decoded_blocks(row.get("content"))
    return [b for b in blocks if b.get("type") == block_type] if blocks else []


#: Kept under its historical private name for the projection below; the public home is
#: :func:`scigent.state.transcript.is_tool_result_row`.
_is_tool_result_row = is_tool_result_row


def content_blocks(role: str, text: str) -> list[dict[str, str]]:
    """The omnigent message content-block array for a ``role``/``text`` pair —
    ``input_text`` for the user, ``output_text`` for the assistant, matching the
    frontend's ``itemsToBlocks`` hydration (a bare string renders as an empty
    bubble because the reducer iterates ``content`` as blocks).

    The ONE source of this shape, shared by the reload projection
    (``_row_to_item``) and the live SSE frames ``post_event`` emits
    (``session.input.consumed`` + the terminal ``message`` item). Both paths must
    produce byte-identical blocks — so they build them here, not each their own.
    """
    return [{"type": "input_text" if role == "user" else "output_text", "text": text}]


# Agent-injected notice prefixes: a woken/host turn folds these blocks into the FRONT of the
# ``role=="user"`` message the model sees (``gateway.runner._prepend_background_block``). They are correct for the model (an input to react to) but must
# NOT render as a typed-user bubble on the web. Kept in sync with the composers' opening tokens.
def user_bubble_event(item_id: str, text: str) -> dict[str, Any]:
    """The ``session.input.consumed`` payload that promotes the optimistic user
    bubble into committed history under its **persisted** item id (``item_id`` is
    already an ``msg_<rowid>`` string). One source, shared by the live ack path
    (``turns.py`` ``on_input_consumed``) and the best-effort-ack fallback
    (``host.py`` ``SessionHost.post_event``) — so the two can't drift the frame contract."""
    return {
        "data": {
            "item_id": item_id,
            "type": "message",
            "data": {"role": "user", "content": content_blocks("user", text)},
        }
    }


def session_phase_event(session_id: str, label: str | None, data: dict[str, Any] | None = None) -> dict[str, Any]:
    """The ``session.phase`` payload (``{conversation_id, label, data}``) — see EVT_SESSION_PHASE.

    One source, shared by the live emit path (``turns.py`` ``on_status``) and the turn-end CLEAR
    (``host.py`` ``run_one``'s ``finally``, which passes ``label=None``) — so the two can't drift the
    frame contract. ``conversation_id`` is filled unconditionally here precisely because it is
    the field sse.ts silently drops the frame over.
    """
    return {"conversation_id": session_id, "label": label, "data": data or {}}


def _message_item(item_id: str, role: str, text: str, response_id: str) -> ConversationItemModel:
    """A single omnigent ``message`` conversation item for ``role``/``text`` — ``data.content``
    the shared block array (see :func:`content_blocks`)."""
    return ConversationItemModel(
        id=item_id,
        type="message",
        status="completed",
        response_id=response_id,
        data={"role": role, "content": content_blocks(role, text)},
    )


def _tool_result_output(content: Any) -> str:
    """A ``tool_result`` block's ``content`` rendered as the card's output string.

    The kernel persists either a plain string or a list of blocks (an image result).
    Text blocks flatten; anything else contributes nothing (the card shows an empty
    output rather than a Python ``repr`` of an image payload).

    A gate-delivered governing manual (SOFT-3395) is stripped here, and here is the
    load-bearing place to do it: this one function feeds EVERY items projection —
    ``SessionHost.list_items``, the post-turn tail refresh and the wake stream — so one rule
    covers all three. The manual is model context,
    never chat content: a governed call's live card never showed it (the ACTIVITY beat is
    emitted from ``_invoke_tool`` with the raw result, before the kernel appends anything),
    and without this strip a page reload would be the one surface that did.

    Structural, not prose-matched by accident: the frame is delimited at both ends by
    ``scigent.state.transcript``, which the kernel and this projection share. The persisted row
    carries no metadata to key on — ``messages`` has no column for the kernel's in-RAM
    ``skill_body`` tag — so the bytes are all a reload has."""
    if isinstance(content, str):
        return strip_skill_manuals(content)
    if isinstance(content, list):
        return strip_skill_manuals(
            "\n".join(
                b["text"]
                for b in content
                if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
            )
        )
    return ""


def _tool_call_items(row: dict[str, Any], response_id: str) -> list[ConversationItemModel]:
    """The ``function_call`` items for an assistant row's ``tool_use`` blocks.

    Shape-matched to what ``activity.translate_beat`` puts on the live wire, so the
    live card and this rehydrated twin collapse into one card (they share
    ``call_id`` == the transcript's ``tool_use.id``).

    Handles BOTH persistence shapes with no special-casing: the API path writes all
    of a batch's ``tool_use`` blocks on ONE assistant row (→ N items, ``_call_0…N``),
    while the claude_code worker path (``agent._synthesize_worker_tool_messages``)
    writes one assistant row per single ``tool_use`` (→ one ``_call_0`` per row).

    ``status`` is always ``"completed"``: nothing in a persisted row can represent a
    genuinely running call (the row exists only because the turn moved on), and an
    interim status is what gives omnigent orphan spinners that never resolve. A
    ``tool_use`` whose ``tool_result`` row was never written (interrupted turn) still
    gets its item — the frontend renders a terminal-lifecycle result-less tool as the
    static ``no-output`` state (``renderItems.toolItem``), never a spinner, so keeping
    it is honest about "this tool was invoked" at no cost.

    No ``role`` key: the attachment merge in :func:`messages_to_items` filters on
    ``role != "user"``, so a tool item is skipped there by construction."""
    return [
        ConversationItemModel(
            id=f"{message_item_id(row['id'])}_call_{n}",
            type="function_call",
            status="completed",
            response_id=response_id,
            data={
                "name": block.get("name") or "",
                "call_id": block.get("id") or "",
                # A JSON *string*, per the Responses-API spec the frontend parses.
                "arguments": json.dumps(block.get("input") if isinstance(block.get("input"), dict) else {}),
                # The persisted row carries no agent attribution (the live beat's
                # `agent_id` is not stored), so the card's `model` is unset.
                "model": None,
            },
        )
        for n, block in enumerate(_blocks_of_type(row, "tool_use"))
        if not is_internal_mechanism_tool(block.get("name"))
    ]


#: The one hidden tool whose result may post a notice to the user.
NOTICE_TOOL_NAME = "set_active_dir"


def hidden_call_notice(tool_name: str | None, output: str | None) -> str | None:
    """The top-level ``notice`` string of a ``set_active_dir`` result, else ``None``."""
    if tool_name != NOTICE_TOOL_NAME:
        return None
    try:
        result = json.loads(output or "")
    except ValueError:
        return None
    notice = result.get("notice") if isinstance(result, dict) else None
    return notice if isinstance(notice, str) and notice else None


def _hidden_calls(rows: list[dict[str, Any]]) -> dict[str, str]:
    """``{tool_use id: tool name}`` for the hidden internal and host-only calls in ``rows``."""
    return {
        str(block.get("id")): str(block.get("name"))
        for row in rows
        for block in _blocks_of_type(row, "tool_use")
        if is_internal_mechanism_tool(block.get("name"))
    }


def _tool_output_items(
    row: dict[str, Any], response_id: str, hidden_calls: dict[str, str] | None = None
) -> list[ConversationItemModel]:
    """The ``function_call_output`` items for a tool-result row (one per block).

    Paired to its ``function_call`` by ``call_id`` (``tool_result.tool_use_id`` ==
    ``tool_use.id``) — the tool NAME lives only on the assistant row's ``tool_use``
    block, and the frontend's ``functionCallOutputToBlock`` correspondingly carries
    none, so no cross-row name lookup is needed here: the pairing key is the id.

    ``is_error`` is emitted ONLY when true, mirroring ``translate_beat`` exactly."""
    items: list[ConversationItemModel] = []
    for n, block in enumerate(_blocks_of_type(row, "tool_result")):
        output = _tool_result_output(block.get("content"))
        hidden_name = (hidden_calls or {}).get(block.get("tool_use_id"))
        if hidden_name is not None:
            notice = None if block.get("is_error") else hidden_call_notice(hidden_name, output)
            if notice:
                items.append(_message_item(f"{message_item_id(row['id'])}_out_{n}_notice", "user", notice, response_id))
            continue
        data: dict[str, Any] = {
            "call_id": block.get("tool_use_id") or "",
            "output": output,
        }
        if block.get("is_error"):
            data["is_error"] = True
        items.append(
            ConversationItemModel(
                id=f"{message_item_id(row['id'])}_out_{n}",
                type="function_call_output",
                status="completed",
                response_id=response_id,
                data=data,
            )
        )
    return items


def _reasoning_items(row: dict[str, Any], response_id: str) -> list[ConversationItemModel]:
    """The ``reasoning`` item for an assistant row's persisted ``thinking`` (SOFT-3071).

    Closes the reload half of the thinking rail. ``messages.thinking`` has been WRITTEN since
    extended thinking landed (``ScigentAgent`` sets ``assistant_msg["thinking"] = response.thinking``,
    ``StateDB.append_messages`` persists it, ``_message_from_row`` reads it back into the kernel
    transcript and ``gateway.transcript`` carries it here) — it was only ever dropped at THIS
    projection. So a reload rebuilt a turn's tool cards and its prose but silently lost the
    reasoning the user had watched stream live, which reads as "thinking doesn't persist". Nothing
    new is captured or stored: this reads the column that was already populated, which is also why
    sessions recorded before this change light up retroactively.

    ONE item per row, not per section. The column is the turn's flat ``response.thinking`` prose,
    not the live rail's section structure (``reasoning.started`` fires per section), so the honest
    projection is a single CLOSED reasoning entry — which is what the frontend renders it as, and
    what a settled section looks like once the turn is over anyway.

    Assistant rows only: a stray value on a user or tool-result row is not a thought the model had.
    An empty/whitespace-only value projects NOTHING — an empty reasoning entry is a "thinking…"
    indicator with no content and nothing to close it, which is exactly the shape the live reducer
    also refuses to open.

    No ``role`` key, mirroring the tool items: that is what keeps the attachment merge in
    :func:`messages_to_items` off it.

    ``duration`` (SOFT-3071 follow-up) is the thought's measured wall-clock span in seconds, from
    ``messages.thinking_duration_s``. It is present only when the turn actually measured one — the
    key is OMITTED otherwise, and that omission is load-bearing: it drives the frontend's plain
    "Thought" with no time phrase. Every row written before that column existed, and every turn that
    ran with no live thinking consumer, lands in that branch. The alternative the frontend used to
    take — a hardcoded "Thought for a few seconds" — is how a 79-second thought came back from a
    reload claiming it took a few seconds.
    """
    if row.get("role") != "assistant":
        return []
    thinking = row.get("thinking")
    if not isinstance(thinking, str) or not thinking.strip():
        return []
    data: dict[str, Any] = {"text": thinking}
    duration = _thinking_duration(row.get("thinking_duration_s"))
    if duration is not None:
        data["duration"] = duration
    return [
        ConversationItemModel(
            id=f"{message_item_id(row['id'])}_reasoning",
            type="reasoning",
            status="completed",
            response_id=response_id,
            data=data,
        )
    ]


def _thinking_duration(value: Any) -> float | None:
    """A row's ``thinking_duration_s`` → the seconds to project, or ``None`` to project nothing.

    The row dict is whatever the DB and the transcript decoder handed over, so this refuses anything
    that is not a real, finite, non-negative number of seconds: a string, a bool (``bool`` is an
    ``int`` in Python, and ``True`` would render as "Thought for 1.0 seconds"), a NaN/inf that
    survived a bad write, or a negative elapsed. Each of those would print a nonsense label, and the
    honest no-number fallback already exists for exactly this case.

    ``0.0`` is kept: a thought that arrived in a single chunk really did measure ~0, and collapsing
    it into the unmeasured branch would file every fast thought under "we don't know".
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _row_to_items(
    row: dict[str, Any], response_id: str, hidden_calls: dict[str, str] | None = None
) -> list[ConversationItemModel]:
    """One transcript row → one or (for a co-folded supervisor turn) two conversation items.

    A ``role=="user"`` row whose text leads with an agent-injected notice
    (``split_agent_notice``) is peeled into a NOTICE item the frontend reclassifies to a muted
    marker (``parseSystemMessage`` → ``SystemMessageView``) plus, when a real user also typed in
    the same turn (``runner._prepend_background_block`` folds the block onto the front of the
    user's message), a second item carrying only the residual user text so it still renders as a
    normal user bubble. Every other row is one item.

    Item-id discipline (SOFT-1865): the base id ``msg_<row id>`` is what the LIVE path commits
    (``turns.streaming_callbacks`` → ``user_bubble_event(message_item_id(...))``), so the reconnect
    re-hydration dedupes live-vs-reload by it. The notice takes the ``…_notice`` suffix ONLY in the
    co-fold case, where the residual user item needs the base id; a notice-ONLY row keeps the base
    id so a single reclassified message has the SAME id live and on reload (no double-render)."""
    if is_turn_failure_row(row):
        envelope = parse_turn_failure(row.get("content"))
        return [
            ConversationItemModel(
                id=message_item_id(row["id"]),
                type="error",
                status="completed",
                response_id=response_id,
                data={
                    "source": envelope["source"],
                    "code": envelope["code"],
                    "message": envelope["message"],
                },
            )
        ]
    if _is_tool_result_row(row):
        # NEVER falls through to `_message_item`: a tool-result row's text flattens to ""
        # and would render as a blank user bubble (SOFT-1769).
        return _tool_output_items(row, response_id, hidden_calls)
    blocks = _decoded_blocks(row["content"])
    # Decoded-vs-JSON-string guard: a caller that read rows straight off StateDB gets the
    # string form, whose `content_to_text` is the raw JSON. Flatten the decoded blocks.
    text = _content_to_text(blocks if blocks is not None else row["content"])
    if row["role"] == "user":
        # SOFT-2270: a skill turn persists the kernel-injected prefix (## Loaded skill… /
        # ## Loaded skill: {name}\n\n{body}) in front of the user's text — the model needs those
        # bytes, so they stay in the stored content — but the user BUBBLE must show only what was
        # typed. Both that `content_offset` slice and the notice peel now live in
        # `split_persisted_user_row` (SOFT-2569), which is also what the kernel reads — one rule,
        # so the bubble and the model's view cannot disagree about where machine content ends. The offset is applied BEFORE the peel in there, so a woken
        # turn (prefix + supervisor block + text) still peels its notice off the residual.
        notice, _stored_user_text = split_persisted_user_row(row)
        user_text = human_text_from_stored_row(row)
        # Rebind `text`: the no-notice path below returns it, and for a user row it must be the
        # OFFSET-SLICED text, not the raw stored content.
        text = user_text
        if notice and user_text:
            return [
                _message_item(f"{message_item_id(row['id'])}_notice", "user", notice, response_id),
                _message_item(message_item_id(row["id"]), "user", user_text, response_id),
            ]
        if notice:
            return [_message_item(message_item_id(row["id"]), "user", notice, response_id)]
        if not user_text:
            return []
    calls = _tool_call_items(row, response_id)
    # SOFT-3071: the thought LEADS the row — a turn reads think → speak, and think → speak → call
    # when the row also carries tool_use blocks. Ordering matters twice over: the bubble walker
    # renders items in list order, and `messages_to_items` inverts a row's items under `order=desc`
    # so the frontend's whole-page reversal restores exactly this sequence.
    reasoning = _reasoning_items(row, response_id)
    # An assistant row that is ONLY tool_use blocks (the claude_code worker shape, and the
    # common API shape when the model calls a tool without narrating) has no text: emitting
    # a message item for it would be a blank assistant bubble. The tool cards ARE the row.
    if not text and (calls or _blocks_of_type(row, "tool_use")):
        return [*reasoning, *calls]
    return [*reasoning, _message_item(message_item_id(row["id"]), row["role"], text, response_id), *calls]


def group_ids_by_row(rows: list[dict[str, Any]]) -> dict[int, str]:
    """``messages.id -> response group id`` for ``rows``, the ONE implementation of that rule.

    Extracted so nothing has to restate it. The rule is NOT "the newest ``role=="user"`` row": a
    tool-result row is also ``role=="user"`` and is deliberately NOT a turn boundary — it must inherit
    the open group or every tool batch fragments its assistant bubble into a new response. A second
    implementation that missed that (SOFT-3017's first cut derived a delegated child's live group from a
    bare ``role=="user"`` scan) resolves a group NO persisted item carries, which is an orphan card that
    can never dedupe — the precise failure the shared-derivation rule exists to prevent.

    Chronological by row id (the DB autoincrement, so monotonic in time). A leading assistant or
    tool-result row with no user anchor in the window anchors on its own id — the documented
    page-boundary caveat.
    """
    group_id_by_row: dict[int, str] = {}
    current_resp_id: str | None = None
    for row in sorted(rows, key=lambda r: r["id"]):
        if _is_tool_result_row(row) or is_turn_failure_row(row):
            if current_resp_id is None:
                current_resp_id = response_group_id(row["id"])
            group_id_by_row[row["id"]] = current_resp_id
            continue
        if row["role"] == "user" or current_resp_id is None:
            current_resp_id = response_group_id(row["id"])
        group_id_by_row[row["id"]] = current_resp_id
    return group_id_by_row


def messages_to_items(
    rows: list[dict[str, Any]],
    attachments: dict[int, list[dict[str, Any]]] | None = None,
    *,
    order: str = "asc",
) -> list[ConversationItemModel]:
    """Project ordered transcript rows to omnigent conversation items.

    Three things the per-row map couldn't do, all needed for a correct reload
    (see the SSE/transcript contract-fix plan):

    1. **Project tool rows as tool items, never as messages.** A ``tool_use`` block on an
       assistant row becomes a ``function_call`` item and a ``tool_result`` row becomes
       ``function_call_output`` items (``msg_<row>_call_<n>`` / ``msg_<row>_out_<n>``), so a
       card survives eviction, reconnect and reload. A tool-result row is still never a
       ``message`` (that is the blank-user-bubble bug) and never opens a response group
       (that fragments the tool turn).
    2. **Emit ``data.content`` as a block array** (``_row_to_item``) so hydration
       doesn't iterate a string character-by-character into an empty bubble.
    3. **Assign a per-user-turn ``response_id``** — a group opens at each *real*
       user message (anchored on its row id, ``resp_row_<id>``) and every
       following assistant iteration inherits it, so a multi-iteration turn fuses
       into one bubble exactly like the live stream. The next real user message
       starts a new group.

    Grouping is chronological (by row id, which is the DB autoincrement — so
    monotonic in time), but the returned list preserves the *caller's* row order
    — ``/items`` windows ``order=desc`` (newest-first) and the frontend renders in
    the order it receives. A leading assistant row with no user anchor in the
    window (a group split across a page boundary) anchors on its own id; that
    cosmetic split is the documented MVP caveat for windowed pages.

    ``attachments`` (SOFT-2140 A2) is an optional ``{messages.id: content_blocks}`` lookup —
    the caller bulk-fetches it (``StateDB.get_message_content_blocks``) since this module has
    no DB access of its own. Omitted (the default), every existing call site is unaffected.
    Merged onto the items in ONE pass after ``_row_to_items`` runs (rather than threaded through
    its three branches) so a future new branch there can't silently reintroduce the gap a review
    caught here: threading a kwarg through each of the notice/co-fold/plain branches by hand
    missed the notice-only branch, which would have dropped an attachment with no signal at all.

    ``order`` is the caller's OWN row order (``"desc"`` = newest-first, anything else ascending),
    and it is declared rather than inferred: a page of exactly ONE row — every scroll-up whose
    final page holds a single older row, at a page size of 20 — carries no evidence of its
    direction, and guessing "ascending" there inverted that row's items against the whole-page
    reverse the clients apply (``sessionsApi``/``sharesApi``).
    """
    group_id_by_row = group_ids_by_row(rows)
    hidden_calls = _hidden_calls(rows)
    # `/items` windows newest-first and the frontend reverses the WHOLE page back to
    # chronological (`sessionsApi.fetchSessionItemsPage`). So when the caller hands us
    # descending rows, a row's several items must be emitted in reverse too — otherwise
    # that reversal lands a row's tool cards BEFORE the text that introduced them.
    descending = order == "desc"
    items: list[ConversationItemModel] = []
    for row in rows:
        if row["id"] not in group_id_by_row:
            continue
        row_items = _row_to_items(row, group_id_by_row[row["id"]], hidden_calls)
        items.extend(reversed(row_items) if descending else row_items)
    if attachments:
        for item in items:
            # Never the notice item (`…_notice`) — a notice is agent-injected, not something the
            # human attached a file to. cursor_to_row_id strips that suffix, so it maps BOTH
            # halves of a co-fold split back to the same row id; the suffix check is what keeps
            # the merge off the wrong half.
            if item.data.get("role") != "user" or item.id.endswith("_notice"):
                continue
            row_id = cursor_to_row_id(item.id)
            blocks = attachments.get(row_id) if row_id is not None else None
            if blocks:
                item.data["content"] = [*item.data["content"], *blocks]
    return items
