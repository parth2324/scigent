"""Opaque JSON-lines (de)serialization for RAW transcript checkpoints.

One ``{role, content}`` object per line — the on-disk form of a lazy RAW-transcript
checkpoint (``StateDB.append_raw_checkpoint`` stores this verbatim, NO LLM summary). Shared
so multiple consumers reuse one round-trippable format: the kernel (serialize the live region
at compaction/close, reconstitute it on load) and the vault exporter (render the raw
transcript into a note). Lives in ``scigent.state`` so the kernel can import it (kernel → state
is the normal direction) without a cycle.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, TypedDict

TURN_FAILURE_ROLE = "scigent_turn_failure"
TURN_FAILURE_VERSION = 1
GENERIC_TURN_FAILURE_MESSAGE = "The turn failed before it could finish. Please try again."


class TurnFailureEnvelope(TypedDict):
    """Sanitized display-only record for a turn-fatal exception."""

    v: int
    source: str
    code: str
    message: str


def normalize_public_turn_failure(exc: BaseException) -> TurnFailureEnvelope:
    """Return the sole public representation of a turn-fatal exception.

    Exception text is private unless its class explicitly opts in with a non-empty
    ``public_message`` attribute.
    """
    public_message = getattr(exc, "public_message", None)
    message = public_message.strip() if isinstance(public_message, str) else ""
    failure_source = getattr(exc, "_scigent_failure_source", None)
    source = failure_source.strip() if isinstance(failure_source, str) else ""
    return {
        "v": TURN_FAILURE_VERSION,
        "source": source,
        "code": type(exc).__name__,
        "message": message or GENERIC_TURN_FAILURE_MESSAGE,
    }


def encode_turn_failure(envelope: Mapping[str, Any]) -> str:
    """Encode a validated public failure envelope for the messages table."""
    return json.dumps(parse_turn_failure(envelope), separators=(",", ":"))


def parse_turn_failure(value: Any) -> TurnFailureEnvelope:
    """Decode a failure marker, failing closed to a fixed generic display value."""
    parsed: Any = value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            parsed = None
    if isinstance(parsed, Mapping):
        source = parsed.get("source")
        code = parsed.get("code")
        message = parsed.get("message")
        if (
            parsed.get("v") == TURN_FAILURE_VERSION
            and isinstance(source, str)
            and isinstance(code, str)
            and bool(code)
            and isinstance(message, str)
            and bool(message)
        ):
            return {
                "v": TURN_FAILURE_VERSION,
                "source": source,
                "code": code,
                "message": message,
            }
    return {
        "v": TURN_FAILURE_VERSION,
        "source": "",
        "code": "TurnFailure",
        "message": GENERIC_TURN_FAILURE_MESSAGE,
    }


def is_turn_failure_row(row: Mapping[str, Any]) -> bool:
    return row.get("role") == TURN_FAILURE_ROLE


def is_model_history_row(row: Mapping[str, Any]) -> bool:
    """Whether a flat transcript row is eligible for provider model history."""
    return row.get("role") in {"user", "assistant"}


def protocol_safe_prefix_index(messages: list[Mapping[str, Any]], start: int = 0) -> int:
    """Advance to the largest provider-valid prefix at or after ``start``.

    Tool-use assistants and their immediately following tool-result user message
    are one indivisible protocol unit. Malformed or unknown input fails closed.
    """
    if start < 0 or start > len(messages):
        raise ValueError("safe-prefix start is outside the transcript")
    index = start
    while index < len(messages):
        message = messages[index]
        role = message.get("role")
        content = message.get("content")
        if role == "user":
            if isinstance(content, list) and any(
                isinstance(block, Mapping) and block.get("type") == "tool_result" for block in content
            ):
                break
            index += 1
            continue
        if role != "assistant":
            break

        if not isinstance(content, list):
            index += 1
            continue
        tool_ids: list[str] = []
        malformed = False
        for block in content:
            if not isinstance(block, Mapping) or block.get("type") != "tool_use":
                continue
            tool_id = block.get("id")
            if not isinstance(tool_id, str) or not tool_id:
                malformed = True
                break
            tool_ids.append(tool_id)
        if malformed or len(tool_ids) != len(set(tool_ids)):
            break
        if not tool_ids:
            index += 1
            continue
        if index + 1 >= len(messages):
            break
        result_message = messages[index + 1]
        result_content = result_message.get("content")
        if result_message.get("role") != "user" or not isinstance(result_content, list):
            break
        result_ids: list[str] = []
        for block in result_content:
            if not isinstance(block, Mapping) or block.get("type") != "tool_result":
                continue
            result_id = block.get("tool_use_id")
            if not isinstance(result_id, str) or not result_id:
                malformed = True
                break
            result_ids.append(result_id)
        if malformed or len(result_ids) != len(set(result_ids)) or set(result_ids) != set(tool_ids):
            break
        index += 2
    return index


def serialize_messages_jsonl(messages: list[dict[str, Any]]) -> str:
    """Serialize a message window to opaque JSON-lines (one {role,content} object per line).

    Only role + content survive — turn_id / loaded_context and other transient bookkeeping are
    dropped, since the row is reconstituted as plain messages on load. Roundtrips with
    :func:`parse_messages_jsonl`.

    Dropping the top-level ``thinking`` / ``tool_calls`` KEYS is safe even for tool turns: ``content``
    is the Anthropic block list (assistant ``tool_use`` + the next user turn's ``tool_result``), so the
    id-paired blocks the API requires for resume live INSIDE ``content`` and round-trip intact — the
    checkpoint is a faithful verbatim copy, tool blocks included (the point of the lazy-RAW design).
    ``tool_calls`` is a redundant convenience mirror of those blocks; the top-level ``thinking`` key is a
    redundant flat-text mirror.

    NOTE — adaptive-thinking blocks ARE preserved and replayed. When thinking is on, the SIGNED thinking
    content-block (``{"type": "thinking", "thinking": ..., "signature": ...}`` or ``redacted_thinking``)
    sits INSIDE ``content`` before the ``tool_use``, so it round-trips verbatim through this serializer.
    That is required, not incidental: a session resumed from a RAW tip whose latest turn has a pending
    ``tool_use`` must re-send that signed block or the Anthropic API rejects the next request. Only the
    redundant flat-text ``thinking`` KEY is dropped — never the signed block in ``content``.
    """
    return "\n".join(json.dumps({"role": m.get("role", "user"), "content": m.get("content", "")}) for m in messages)


def parse_messages_jsonl(s: str) -> list[dict[str, Any]]:
    """Parse a RAW-checkpoint JSON-lines blob back into ``[{role, content}, ...]``.

    Tolerant of blank lines and malformed rows (skipped) so a partially-corrupt raw row still
    yields whatever messages parse cleanly. Inverse of :func:`serialize_messages_jsonl`.
    """
    out: list[dict[str, Any]] = []
    for line in s.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            o = json.loads(line)
        except Exception:  # noqa: BLE001 — tolerate a malformed line; skip it
            continue
        if isinstance(o, dict) and "role" in o and "content" in o:
            out.append({"role": o["role"], "content": o["content"]})
    return out


#: Prefixes that mark a machine-composed notice block on a persisted USER row.
#:
#: Lives here rather than in a UI layer because two subsystems need the same rule and the kernel
#: cannot import a platform module (SOFT-2569). ``scigent.session_host.frames`` imports from here
#: and does not re-export these names, so THIS module is the only import path — never a silently
#: divergent second copy.
_NOTICE_PREFIXES = ("[supervisor:", "[background task")


def split_agent_notice(text: str) -> tuple[str, str]:
    """Split a persisted user message into ``(notice_text, user_text)``.

    The composers join notice blocks with ``\\n\\n`` and then append ``"\\n\\n" + user_text``
    (``runner.py``), and each block is a single ``\\n\\n``-delimited chunk (its own lines are
    ``\\n``-joined) that ALWAYS ends with ``]`` (``lines[-1] += "]"``). So the boundary is found
    by classifying leading ``\\n\\n`` chunks: a chunk that starts with a known notice prefix AND
    ends with ``]`` is a notice block; the first chunk that isn't begins the real user text, and
    everything from there (rejoined with ``\\n\\n``) is the user text. Requiring the closing ``]``
    (matching the composer) keeps ordinary prose that merely opens with the token — e.g.
    ``[supervisor: mode] please turn it on`` — from being mis-classified and vanishing as a raw
    user bubble. Robust to a ``]`` embedded mid-block (the findings-ids list) because the split is
    by ``\\n\\n`` chunk, not by bracket.

    Returns ``("", text)`` unchanged when there is no leading notice — the common typed-message
    case, including a user message that itself contains a blank line.
    """
    if not text.startswith(_NOTICE_PREFIXES):
        return "", text
    chunks = text.split("\n\n")
    i = 0
    while i < len(chunks) and chunks[i].startswith(_NOTICE_PREFIXES) and chunks[i].rstrip().endswith("]"):
        i += 1
    return "\n\n".join(chunks[:i]), "\n\n".join(chunks[i:])


def content_to_text(content: Any) -> str:
    """Flatten a stored ``content`` cell to plain text. User rows are strings; assistant rows may
    be an Anthropic block list. Non-text blocks are dropped."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            b["text"]
            for b in content
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        )
    return ""


def split_persisted_user_row(row: Mapping[str, Any]) -> tuple[str, str]:
    """A persisted user row decoded into ``(notice_text, user_text)``.

    THE canonical rule, and it is the composite that matters — not its three steps. Sharing only
    the leaf helpers still let the two callers sequence them differently, which is the same drift
    one level up: two readers of the same row would disagree about where the machine content ends
    and the human's words begin.

    The order is load-bearing. ``content_offset`` is sliced FIRST, because a woken turn persists as
    ``turn_prefix + notice + text`` and peeling the notice first would leave the injected prefix
    attached to it.
    """
    text = content_to_text(row.get("content"))
    offset = row.get("content_offset")
    if isinstance(offset, int) and 0 < offset <= len(text):
        text = text[offset:]
    return split_agent_notice(text)


def human_text_from_row(row: Mapping[str, Any]) -> str:
    """The text a human actually TYPED, recovered from a persisted ``messages`` row.

    The single canonical rule, because a persisted user row is not the user's words: the kernel
    stores ``turn_prefix + "\\n\\n" + worker_prompt``, where ``turn_prefix`` may be an injected
    skill body or the data-query hint and ``worker_prompt`` already carries any machine
    ``fold_prefix``. Only ``content_offset`` is stored alongside it.

    Two steps, in this order — the order matters, because a woken turn is
    ``prefix + notice + text`` and peeling the notice first would leave the prefix attached:

    1. slice off ``content_offset`` (the index where the user's own text begins);
    2. peel leading machine notice blocks with :func:`split_agent_notice`.

    Exactly what ``scigent.session_host.frames`` does to build the user bubble. Factored out so
    no other reader can drift from the projection the user sees: two implementations of "what did
    the human say" that disagree is how a supervisor notice gets relabelled as the human's words.
    """
    return split_persisted_user_row(row)[1]


def human_text_from_stored_row(row: Mapping[str, Any]) -> str:
    """:func:`human_text_from_row`, but for a row read STRAIGHT OUT of ``messages``.

    Present string ``ingress_text`` is authoritative provenance and returns exactly, including
    ``""``. Absent/NULL ingress is the historical compatibility shape and falls through to the
    stored-content grammar; malformed non-string values use that same fail-open fallback.

    The fallback's extra step is a JSON decode of ``content``. A tool turn persists as
    ``role='user'`` whose content is an Anthropic *block list*, and the column stores a list as a
    JSON string. :func:`content_to_text` flattens a decoded list (dropping non-text blocks) but
    passes a string through verbatim — so without the decode a persisted tool-result row yields the
    literal text ``[{"type": "tool_result", ...}]``, which is non-empty and therefore reads as
    "the human said something".

    That distinction is a BOUNDARY, not a cosmetic one, which is why this lives here rather than in
    any one caller: it is the shared "did a human say this" predicate (the session ledger's user-ask
    source reads it). A row whose result here is blank carries no human-authored text. Two
    implementations of that test could disagree, and the disagreement would be a tool result
    recorded as the researcher's words.

    Total: undecodable content falls back to the verbatim-string reading rather than raising.
    """
    # A present string is positive ingress provenance, including the empty string used by
    # machine-only turns. NULL/absent historical rows and malformed non-string values retain the
    # compatibility fallback below; NULL was intentionally never backfilled.
    ingress_text = row.get("ingress_text")
    if isinstance(ingress_text, str):
        return ingress_text

    content = row.get("content")
    if isinstance(content, str) and content.startswith("["):
        try:
            decoded = json.loads(content)
        except ValueError:
            decoded = None
        if isinstance(decoded, list):
            row = {**row, "content": decoded}
    return human_text_from_row(row)


# --- Gate-delivered skill manuals (SOFT-3395) -------------------------------------------------
#
# A governing manual is appended to the model-facing ``tool_result`` of the call it governs, so the
# model reads the procedure while the call it triggered still executes. The bytes are model context,
# NOT chat content: no human-facing projection may render them, and the persisted row is the only
# thing a reload has (``messages`` carries no metadata column for this — the kernel's ``skill_body``
# message tag lives in RAM only). So the frame below is the WHOLE contract. It is self-describing on
# purpose: every reader — the web items projection, the share snapshot, the transcript evictor —
# recognises a manual from the persisted bytes alone.
#
# Delimited at BOTH ends, and the manual is always a SUFFIX. The terminator makes a strip a bounded
# slice rather than "drop everything after the marker", so a manual can never swallow the real tool
# output that precedes it, and ``tool_cache.expand.parse_served_key`` keeps finding its keyed-stub
# sentinel at byte zero.
SKILL_MANUAL_FRAME = (
    "[skill:inject] Governing manual for the tool called above, delivered with its result. "
    "The call was not withheld — follow this manual when reading this result and on every "
    "subsequent call it governs."
)
SKILL_MANUAL_OPEN = "[skill:inject]"
SKILL_MANUAL_CLOSE = "[skill:inject:end]"
#: The common prefix of BOTH markers — what has to be absent from non-kernel bytes for the strip to
#: be sound. See :func:`neutralize_skill_markers`.
SKILL_MANUAL_OPEN_PREFIX = "[skill:inject"


#: What a neutralized marker becomes. A middle dot, so the text still READS as the marker to a human
#: debugging a transcript, while no longer matching ``SKILL_MANUAL_OPEN``/``CLOSE`` byte-for-byte.
_NEUTRALIZED_PREFIX = "[skill\u00b7inject"


def neutralize_skill_markers(text: str) -> str:
    """Defang any frame marker in bytes the kernel did not author. THE precondition for the strip.

    Without this the strip is an attacker primitive, in both directions. Tool output is untrusted
    external text (a fetched page, a job log, a file read, a foreign MCP server), and it is rendered
    to the user through ``strip_skill_manuals``. A tool result that CONTAINS ``[skill:inject]`` would
    therefore have its own tail deleted from every human-facing projection while the model still read
    it in full — content hidden from the user by the very rule meant to hide only kernel bytes. And
    because the frame text is a fixed public string, forged bytes would additionally be presented to
    the MODEL under a kernel framing that tells it to follow them as a governing procedure.

    So the marker is treated as a reserved delimiter and escaped out of every non-kernel byte at one
    seam: the tool-output ingest boundary in ``ScigentAgent._invoke_tool``, before the cache put and
    therefore before every serve. After that the ONLY frame markers that can appear in a tool result
    are the ones the kernel appended, which is precisely the assumption ``strip_skill_manuals``
    needs. Applied to a skill body too, so a manual that documents this mechanism cannot close its
    own frame early and leak its tail.

    Idempotent, and a no-op on the overwhelming majority of results (the literal never occurs).
    """
    if SKILL_MANUAL_OPEN_PREFIX not in text:
        return text
    return text.replace(SKILL_MANUAL_OPEN_PREFIX, _NEUTRALIZED_PREFIX)


def frame_skill_manual(body: str) -> str:
    """Return the exact model-visible manual payload, framed for later structural removal."""
    return f"{SKILL_MANUAL_FRAME}\n\n{neutralize_skill_markers(body)}\n\n{SKILL_MANUAL_CLOSE}"


def append_skill_manual(content: str, manual: str) -> str:
    """Append a framed manual to a text tool result, as a suffix and separated from the payload."""
    return f"{content}\n\n{manual}" if content else manual


def strip_skill_manuals(text: str) -> str:
    """Return ``text`` with every framed manual removed — THE rule for human-facing projections.

    An unterminated frame (a truncated or trimmed result) drops its tail: the alternative is
    rendering half a procedure manual to a chat reader, which is the leak this exists to prevent.
    """
    if SKILL_MANUAL_OPEN not in text:
        return text
    kept: list[str] = []
    rest = text
    while True:
        start = rest.find(SKILL_MANUAL_OPEN)
        if start == -1:
            kept.append(rest)
            break
        kept.append(rest[:start])
        end = rest.find(SKILL_MANUAL_CLOSE, start)
        if end == -1:
            break
        rest = rest[end + len(SKILL_MANUAL_CLOSE) :]
    return "".join(kept).rstrip()


def decode_block_list(content: Any) -> list[dict[str, Any]] | None:
    """A row's ``content`` as an Anthropic block list, or ``None`` when it isn't one.

    Rows reach callers DECODED through the gateway path (``runner.transcript`` →
    ``_message_from_row`` → ``_decode_db_content``), but a direct ``StateDB.load_transcript()``
    (and the share export's ``share_transcript_page``) yields the raw JSON **string** — so a
    caller that bypasses the gateway must not silently lose every tool block. Decode the string
    form here, once, and let every tool-block reader go through this.
    """
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    if isinstance(content, str) and content.startswith("["):
        try:
            decoded = json.loads(content)
        except ValueError:
            return None
        if isinstance(decoded, list):
            return [b for b in decoded if isinstance(b, dict)]
    return None


def is_tool_result_row(row: Mapping[str, Any]) -> bool:
    """A persisted tool-result row — ``role=="user"`` whose decoded content is a non-empty
    block-list of ``tool_result`` blocks (``agent.py`` appends these after a tool batch; ONE row
    per tool BATCH, so it can carry several).

    These are model-context rows, not chat *messages*: rendering one as a message produces the
    blank-user-bubble bug (SOFT-1769). The conversation-item projection
    (``scigent.session_host.frames``) projects them as ``function_call_output`` items, and the
    share export keeps their raw content rather than reading them as human text. A real user
    message persists a plain string, so the block-list test alone already excludes it.
    """
    if row.get("role") != "user":
        return False
    blocks = decode_block_list(row.get("content"))
    return bool(blocks) and all(b.get("type") == "tool_result" for b in blocks)


def started_at_to_epoch(value: Any) -> int:
    """A session's ``started_at`` → integer epoch **seconds**.

    ``recent_sessions`` returns ``started_at`` as a naive-UTC ``"%Y-%m-%d %H:%M:%S"`` string
    (from PG's ``CURRENT_TIMESTAMP`` cast, sub-second precision), NOT epoch. A missing or
    unparseable value degrades to ``0`` (epoch) rather than raising. ``fromisoformat`` accepts the
    space separator and optional fractional seconds; the value is naive UTC, so stamp UTC before
    taking the timestamp. Decoded in exactly this one place.
    """
    if not isinstance(value, str):
        return 0
    try:
        return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return 0
