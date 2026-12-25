"""Delegation lineage model + query (h7, SOFT-1514).

Pure: builds an in-memory tree from the state DB by walking ``sessions.parent_session_id``,
joining per-node cost (``cost_ledger``), tool count (``tool_audit``), and the durable outcome
(``status``/``exit_reason``/``ended_at``) stamped by the delegation layer. NO rich/CLI imports —
the ``scigent delegation tree`` admin command renders it (``scigent/cli.py``).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import stat
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, TypedDict

# Delegation is host-only at depth <= max_delegation_depth (3 today); 12 is a generous backstop
# so a pathological/cyclic lineage can never recurse unboundedly.
_MAX_DEPTH = 12

# SOFT-2844 (D2): exit reasons that mean the child was STOPPED before finishing its work.
# ``ScigentAgent._delegation_stop`` returns ``"cancelled"`` when the cancel Event fires; the interrupt
# paths stamp ``"interrupted_by_user"``. Kept HERE, beside ``classify_exit``, as the single home.
_STOPPED_EXIT_REASONS = frozenset({"cancelled", "interrupted_by_user"})

# Governance stops with a durable child transcript. ``governing_brief_superseded`` can only appear on
# LEGACY rows now (the research brief and its delegate pin were removed, LEDGER_ONLY.md D4); it stays
# so such a row still reads as a retrievable stop rather than a silent success.
_RETRIEVABLE_STOPPED_EXIT_REASONS = frozenset({"governing_brief_superseded"})

# Plan §3.2.9 / §3.3: exit reasons stamped by the fan-out process-B path
# (``scigent.delegation.fanout_bridge``), kept HERE beside ``classify_exit`` as their single home.
# Only that path produces them, so legacy rows classify exactly as before. A fan-out child the
# user or supervisor stopped buckets ``stopped`` (its mirrored transcript is the partial result);
# every other fan-out reason is a failure.
FANOUT_STOPPED_EXIT_REASONS = frozenset({"fanout_stopped"})
FANOUT_FAILED_EXIT_REASONS = frozenset(
    {
        "fanout_dispatch_failed",
        "fanout_capacity_timeout",
        "fanout_stalled",
        "fanout_process_lost",
        "fanout_memory_pressure",
    }
)

# ``delegate_runtime.fanout_state`` values before the child's subagent has started (§3.2.9). An
# ``active`` row in one of these states presents as "launching" — the frontend's existing
# ``current_task_status`` value — instead of "Working".
FANOUT_LAUNCHING_STATES = frozenset({"minted", "queued", "dispatched"})

ArtifactManifestKind = Literal["figure", "table", "data", "script", "log", "report", "viewer", "other"]


class ArtifactManifestEntry(TypedDict):
    label: str
    path: str
    kind: ArtifactManifestKind
    size_bytes: int


class ArtifactManifest(TypedDict):
    version: Literal[1]
    child_session_id: str
    entries: list[ArtifactManifestEntry]
    has_more: bool
    next_cursor: str | None
    page_bytes: int
    byte_limit: int
    skipped_entries: int
    degradation: dict[str, str] | None
    reader: dict[str, str]


class EvidenceFragment(TypedDict):
    record_key: str
    byte_offset: int
    record_complete: bool
    data: str


class EvidencePage(TypedDict):
    records: list[dict[str, Any]]
    fragment: EvidenceFragment | None
    body: str
    next_cursor: str | None
    has_more: bool
    page_bytes: int
    byte_limit: int


class EvidenceCursorError(ValueError):
    """An opaque evidence cursor is malformed or not bound to this request."""


@dataclass(frozen=True, slots=True)
class EvidenceCursor:
    child_session_id: str
    view: str
    roles: tuple[str, ...]
    record_key: str
    byte_offset: int


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def encode_evidence_cursor(
    *,
    child_session_id: str,
    view: str,
    roles: tuple[str, ...],
    record_key: str,
    byte_offset: int,
) -> str:
    payload = _canonical_json(
        {
            "v": 1,
            "child_session_id": child_session_id,
            "view": view,
            "roles": list(roles),
            "record_key": record_key,
            "byte_offset": byte_offset,
        }
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_evidence_cursor(
    encoded: str,
    *,
    child_session_id: str,
    view: str,
    roles: tuple[str, ...],
) -> EvidenceCursor:
    try:
        if not isinstance(encoded, str) or not encoded:
            raise ValueError("empty cursor")
        padding = "=" * (-len(encoded) % 4)
        raw = base64.b64decode(encoded + padding, altchars=b"-_", validate=True)
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict) or set(payload) != {
            "v",
            "child_session_id",
            "view",
            "roles",
            "record_key",
            "byte_offset",
        }:
            raise ValueError("bad cursor shape")
        if payload["v"] != 1:
            raise ValueError("bad cursor version")
        if payload["child_session_id"] != child_session_id or payload["view"] != view:
            raise ValueError("cursor target mismatch")
        if payload["roles"] != list(roles):
            raise ValueError("cursor role mismatch")
        record_key = payload["record_key"]
        byte_offset = payload["byte_offset"]
        if not isinstance(record_key, str) or not record_key:
            raise ValueError("bad record key")
        if isinstance(byte_offset, bool) or not isinstance(byte_offset, int) or byte_offset < 0:
            raise ValueError("bad byte offset")
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise EvidenceCursorError("invalid_cursor") from exc
    return EvidenceCursor(
        child_session_id=child_session_id,
        view=view,
        roles=roles,
        record_key=record_key,
        byte_offset=byte_offset,
    )


def _evidence_page_body(
    records: list[dict[str, Any]],
    fragment: EvidenceFragment | None,
    body_metadata: dict[str, Any] | None = None,
) -> str:
    value: dict[str, Any] = {"fragment": fragment, "records": records}
    if body_metadata is not None:
        value.update(body_metadata)
    return _canonical_json(value)


def _fragment_record(
    *,
    record_text: str,
    record_key: str,
    byte_offset: int,
    byte_limit: int,
    body_metadata: dict[str, Any] | None = None,
) -> tuple[EvidenceFragment, str, int]:
    encoded = record_text.encode("utf-8")
    if byte_offset > len(encoded):
        raise EvidenceCursorError("invalid_cursor")
    try:
        remainder = encoded[byte_offset:].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EvidenceCursorError("invalid_cursor") from exc
    low, high = 0, len(remainder)
    best: tuple[EvidenceFragment, str, int] | None = None
    while low <= high:
        midpoint = (low + high) // 2
        data = remainder[:midpoint]
        next_offset = byte_offset + len(data.encode("utf-8"))
        fragment: EvidenceFragment = {
            "record_key": record_key,
            "byte_offset": byte_offset,
            "record_complete": next_offset == len(encoded),
            "data": data,
        }
        body = _evidence_page_body([], fragment, body_metadata)
        if len(body.encode("utf-8")) <= byte_limit:
            best = (fragment, body, next_offset)
            low = midpoint + 1
        else:
            high = midpoint - 1
    if best is None or (best[2] == byte_offset and byte_offset < len(encoded)):
        raise ValueError("byte_limit is too small for evidence page metadata")
    return best


def page_evidence_records(
    *,
    records: list[tuple[str, dict[str, Any]]],
    child_session_id: str,
    view: str,
    roles: tuple[str, ...],
    cursor: str | EvidenceCursor | None,
    byte_limit: int,
    body_metadata: dict[str, Any] | None = None,
) -> EvidencePage:
    """Page canonical JSON records, fragmenting an oversized record losslessly."""
    decoded = (
        decode_evidence_cursor(
            cursor,
            child_session_id=child_session_id,
            view=view,
            roles=roles,
        )
        if isinstance(cursor, str)
        else cursor
    )
    start_index = 0
    byte_offset = 0
    if decoded is not None:
        if decoded.child_session_id != child_session_id or decoded.view != view or decoded.roles != roles:
            raise EvidenceCursorError("invalid_cursor")
        try:
            start_index = next(index for index, (key, _) in enumerate(records) if key == decoded.record_key)
        except StopIteration as exc:
            raise EvidenceCursorError("invalid_cursor") from exc
        byte_offset = decoded.byte_offset

    if start_index >= len(records):
        body = _evidence_page_body([], None, body_metadata)
        return {
            "records": [],
            "fragment": None,
            "body": body,
            "next_cursor": None,
            "has_more": False,
            "page_bytes": len(body.encode("utf-8")),
            "byte_limit": byte_limit,
        }

    key, first_record = records[start_index]
    first_text = _canonical_json(first_record)
    if byte_offset:
        fragment, body, next_offset = _fragment_record(
            record_text=first_text,
            record_key=key,
            byte_offset=byte_offset,
            byte_limit=byte_limit,
            body_metadata=body_metadata,
        )
        record_complete = fragment["record_complete"]
        next_index = start_index + 1 if record_complete else start_index
        next_cursor = (
            encode_evidence_cursor(
                child_session_id=child_session_id,
                view=view,
                roles=roles,
                record_key=records[next_index][0],
                byte_offset=0 if record_complete else next_offset,
            )
            if next_index < len(records)
            else None
        )
        return {
            "records": [],
            "fragment": fragment,
            "body": body,
            "next_cursor": next_cursor,
            "has_more": next_cursor is not None,
            "page_bytes": len(body.encode("utf-8")),
            "byte_limit": byte_limit,
        }

    page_records: list[dict[str, Any]] = []
    next_index = start_index
    while next_index < len(records):
        candidate = [*page_records, records[next_index][1]]
        candidate_body = _evidence_page_body(candidate, None, body_metadata)
        if len(candidate_body.encode("utf-8")) > byte_limit:
            break
        page_records = candidate
        next_index += 1

    if not page_records:
        fragment, body, next_offset = _fragment_record(
            record_text=first_text,
            record_key=key,
            byte_offset=0,
            byte_limit=byte_limit,
            body_metadata=body_metadata,
        )
        record_complete = fragment["record_complete"]
        next_index = start_index + 1 if record_complete else start_index
        next_cursor = (
            encode_evidence_cursor(
                child_session_id=child_session_id,
                view=view,
                roles=roles,
                record_key=records[next_index][0],
                byte_offset=0 if record_complete else next_offset,
            )
            if next_index < len(records)
            else None
        )
        return {
            "records": [],
            "fragment": fragment,
            "body": body,
            "next_cursor": next_cursor,
            "has_more": next_cursor is not None,
            "page_bytes": len(body.encode("utf-8")),
            "byte_limit": byte_limit,
        }

    body = _evidence_page_body(page_records, None, body_metadata)
    next_cursor = (
        encode_evidence_cursor(
            child_session_id=child_session_id,
            view=view,
            roles=roles,
            record_key=records[next_index][0],
            byte_offset=0,
        )
        if next_index < len(records)
        else None
    )
    return {
        "records": page_records,
        "fragment": None,
        "body": body,
        "next_cursor": next_cursor,
        "has_more": next_cursor is not None,
        "page_bytes": len(body.encode("utf-8")),
        "byte_limit": byte_limit,
    }


_ARTIFACT_KIND_BY_SUFFIX: dict[str, ArtifactManifestKind] = {
    ".png": "figure",
    ".jpg": "figure",
    ".jpeg": "figure",
    ".svg": "figure",
    ".gif": "figure",
    ".csv": "table",
    ".tsv": "table",
    ".xlsx": "table",
    ".parquet": "data",
    ".json": "data",
    ".jsonl": "data",
    ".h5": "data",
    ".hdf5": "data",
    ".py": "script",
    ".r": "script",
    ".sh": "script",
    ".js": "script",
    ".ts": "script",
    ".log": "log",
    ".txt": "report",
    ".md": "report",
    ".pdf": "report",
    ".html": "viewer",
    ".htm": "viewer",
}


def _artifact_record_key(label: str) -> str:
    """Return a compact stable cursor key while the full child label stays in record data."""
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _artifact_manifest_degradation(child_session_id: str, byte_limit: int) -> ArtifactManifest:
    body = _evidence_page_body([], None)
    return {
        "version": 1,
        "child_session_id": child_session_id,
        "entries": [],
        "has_more": False,
        "next_cursor": None,
        "page_bytes": len(body.encode("utf-8")),
        "byte_limit": byte_limit,
        "skipped_entries": 0,
        "degradation": {
            "code": "artifact_manifest_scan_failed",
            "detail": "Artifact root could not be scanned.",
        },
        "reader": {
            "tool": "read_delegation_evidence",
            "view": "artifacts",
            "child_session_id": child_session_id,
        },
    }


def _scan_artifact_entries(
    artifact_dir: str | None,
) -> tuple[list[ArtifactManifestEntry], int, dict[str, str] | None]:
    if not artifact_dir:
        return (
            [],
            0,
            {
                "code": "artifact_manifest_scan_failed",
                "detail": "Artifact root could not be scanned.",
            },
        )
    try:
        root = Path(artifact_dir).resolve(strict=True)
        if not root.is_dir():
            raise OSError("artifact root is not a directory")
        candidates = list(root.rglob("*"))
    except (OSError, RuntimeError):
        return (
            [],
            0,
            {
                "code": "artifact_manifest_scan_failed",
                "detail": "Artifact root could not be scanned.",
            },
        )

    entries: list[ArtifactManifestEntry] = []
    skipped_entries = 0
    for candidate in candidates:
        try:
            if candidate.is_symlink():
                skipped_entries += 1
                continue
            resolved = candidate.resolve(strict=True)
            label = resolved.relative_to(root).as_posix()
            file_stat = resolved.stat(follow_symlinks=False)
            if not stat.S_ISREG(file_stat.st_mode):
                if not stat.S_ISDIR(file_stat.st_mode):
                    skipped_entries += 1
                continue
        except (OSError, RuntimeError, ValueError):
            skipped_entries += 1
            continue
        entries.append(
            {
                "label": label,
                "path": str(resolved),
                "kind": _ARTIFACT_KIND_BY_SUFFIX.get(resolved.suffix.lower(), "other"),
                "size_bytes": file_stat.st_size,
            }
        )
    entries.sort(key=lambda entry: entry["label"])
    return entries, skipped_entries, None


def build_artifact_manifest(
    *,
    child_session_id: str,
    artifact_dir: str | None,
    byte_limit: int,
    cursor: str | None = None,
) -> ArtifactManifest:
    """Build a bounded snapshot from a recorded child artifact root without following links."""
    entries, skipped_entries, degradation = _scan_artifact_entries(artifact_dir)
    if degradation is not None:
        return _artifact_manifest_degradation(child_session_id, byte_limit)
    page = page_evidence_records(
        records=[(_artifact_record_key(entry["label"]), entry) for entry in entries],
        child_session_id=child_session_id,
        view="artifacts",
        roles=(),
        cursor=cursor,
        byte_limit=byte_limit,
    )
    return {
        "version": 1,
        "child_session_id": child_session_id,
        "entries": page["records"],
        "has_more": page["has_more"],
        "next_cursor": page["next_cursor"],
        "page_bytes": page["page_bytes"],
        "byte_limit": byte_limit,
        "skipped_entries": skipped_entries,
        "degradation": None,
        "reader": {
            "tool": "read_delegation_evidence",
            "view": "artifacts",
            "child_session_id": child_session_id,
        },
    }


def page_artifact_evidence(
    *,
    child_session_id: str,
    artifact_dir: str | None,
    cursor: str | EvidenceCursor | None,
    byte_limit: int,
) -> EvidencePage:
    """Return a read-only artifact metadata page from the child's recorded root."""
    entries, skipped_entries, degradation = _scan_artifact_entries(artifact_dir)
    records: list[tuple[str, dict[str, Any]]] = [(_artifact_record_key(entry["label"]), entry) for entry in entries]
    page = page_evidence_records(
        records=records,
        child_session_id=child_session_id,
        view="artifacts",
        roles=(),
        cursor=cursor,
        byte_limit=byte_limit,
        body_metadata={"skipped_entries": skipped_entries, "degradation": degradation},
    )
    return page


def _transcript_evidence_record(row: dict[str, Any]) -> dict[str, Any]:
    tool_calls = row.get("tool_calls")
    if isinstance(tool_calls, str):
        try:
            tool_calls = json.loads(tool_calls)
        except json.JSONDecodeError:
            tool_calls = None
    return {
        "message_id": int(row["id"]),
        "turn_id": row.get("turn_id"),
        "role": row.get("role"),
        "content": row.get("content"),
        "tool_calls": tool_calls,
    }


def page_transcript_evidence(
    *,
    db: Any,
    child_session_id: str,
    roles: tuple[str, ...],
    cursor: str | EvidenceCursor | None,
    byte_limit: int,
) -> EvidencePage:
    """Return a role-filtered, session-bound transcript byte page."""
    if not roles or any(role not in {"assistant", "user"} for role in roles):
        raise ValueError("invalid transcript roles")
    decoded = (
        decode_evidence_cursor(
            cursor,
            child_session_id=child_session_id,
            view="transcript",
            roles=roles,
        )
        if isinstance(cursor, str)
        else cursor
    )
    maximum_records = max(2, byte_limit)
    selected: list[dict[str, Any]] = []
    after: int | None = None
    storage_has_more = False

    if decoded is not None:
        try:
            message_id = int(decoded.record_key)
        except ValueError as exc:
            raise EvidenceCursorError("invalid_cursor") from exc
        point = db.get_transcript_message(child_session_id, message_id)
        if point is None or point.get("role") not in roles:
            raise EvidenceCursorError("invalid_cursor")
        selected.append(point)
        after = message_id

    while len(selected) < maximum_records:
        window_limit = maximum_records - len(selected)
        rows, storage_has_more = db.load_transcript_page(
            child_session_id,
            limit=window_limit,
            order="asc",
            after=after,
        )
        if not rows:
            break
        after = int(rows[-1]["id"])
        selected.extend(row for row in rows if row.get("role") in roles)
        if not storage_has_more:
            break

    records = [(str(row["id"]), _transcript_evidence_record(row)) for row in selected]
    page = page_evidence_records(
        records=records,
        child_session_id=child_session_id,
        view="transcript",
        roles=roles,
        cursor=decoded,
        byte_limit=byte_limit,
    )
    if page["next_cursor"] is None and storage_has_more and after is not None:
        scan_after = after
        while True:
            rows, more = db.load_transcript_page(
                child_session_id,
                limit=maximum_records,
                order="asc",
                after=scan_after,
            )
            matching = next((row for row in rows if row.get("role") in roles), None)
            if matching is not None:
                page["next_cursor"] = encode_evidence_cursor(
                    child_session_id=child_session_id,
                    view="transcript",
                    roles=roles,
                    record_key=str(matching["id"]),
                    byte_offset=0,
                )
                page["has_more"] = True
                break
            if not rows or not more:
                break
            scan_after = int(rows[-1]["id"])
    return page


def _tool_evidence_record(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "audit_id": int(row["audit_id"]),
        "turn_id": row.get("turn_id"),
        "tool_name": row.get("tool_name"),
        "args": row.get("args", {}),
        "result_summary": row.get("result_summary"),
        "success": row.get("success"),
        "effective_ok": row.get("effective_ok"),
        "error": row.get("error"),
    }


def page_tool_evidence(
    *,
    db: Any,
    child_session_id: str,
    cursor: str | EvidenceCursor | None,
    byte_limit: int,
) -> EvidencePage:
    """Return an ordered, session-bound tool-audit byte page."""
    decoded = (
        decode_evidence_cursor(
            cursor,
            child_session_id=child_session_id,
            view="tools",
            roles=(),
        )
        if isinstance(cursor, str)
        else cursor
    )
    maximum_records = max(2, byte_limit)
    rows: list[dict[str, Any]] = []
    after: int | None = None
    if decoded is not None:
        try:
            audit_id = int(decoded.record_key)
        except ValueError as exc:
            raise EvidenceCursorError("invalid_cursor") from exc
        point = db.get_tool_call(child_session_id, audit_id)
        if point is None:
            raise EvidenceCursorError("invalid_cursor")
        rows.append(point)
        after = audit_id
    following, storage_has_more = db.load_tool_calls_page(
        child_session_id,
        limit=maximum_records - len(rows),
        after=after,
    )
    rows.extend(following)
    records = [(str(row["audit_id"]), _tool_evidence_record(row)) for row in rows]
    page = page_evidence_records(
        records=records,
        child_session_id=child_session_id,
        view="tools",
        roles=(),
        cursor=decoded,
        byte_limit=byte_limit,
    )
    if page["next_cursor"] is None and storage_has_more and rows:
        next_rows, _ = db.load_tool_calls_page(
            child_session_id,
            limit=1,
            after=int(rows[-1]["audit_id"]),
        )
        if next_rows:
            page["next_cursor"] = encode_evidence_cursor(
                child_session_id=child_session_id,
                view="tools",
                roles=(),
                record_key=str(next_rows[0]["audit_id"]),
                byte_offset=0,
            )
            page["has_more"] = True
    return page


def is_stopped_exit_reason(exit_reason: str | None) -> bool:
    """Did this exit reason mean the child was STOPPED, rather than finishing or failing on its own?

    The public reader for :data:`_STOPPED_EXIT_REASONS`, added (SOFT-3152) so the parked-delegate
    delivery path can treat a stop as its own outcome without importing a private name or restating
    the membership test. Distinct from ``terminal_status(...) == "error"``: a stopped child buckets
    ``completed`` (it reached a terminal state cleanly) and is separated from a real completion by
    ``delivered_ok``, not by its bucket."""
    return exit_reason in _STOPPED_EXIT_REASONS


@dataclass(frozen=True)
class ExitVerdict:
    """The complete verdict on a child's ``exit_reason`` — the ONE classifier both the glyph renderer
    and the result envelope derive from (SOFT-2844 D2 review).

    Two facets that used to be answered by two separate functions, which is how the "narrated success
    carrying nothing" bug kept coming back — a consumer that wanted MERIT reached for the LIFECYCLE
    bucket. They are now computed together, once, and named so a consumer cannot pick the wrong one:

    * ``status`` — the coarse LIFECYCLE bucket for the glyph/colour/tree (``active`` / ``completed`` /
      ``error`` / ``timeout``). Answers "what terminal state did it reach?" A cancelled child buckets
      ``completed`` here on purpose: the tree describes lifecycle, and it DID reach a terminal state.
    * ``delivered_ok`` — the MERIT facet. Answers "is there usable work here?" — the flag every result
      envelope's ``ok`` derives from. False for an ``error`` bucket AND for a STOPPED child (cancelled /
      interrupted), which reaches ``completed`` lifecycle but produced nothing usable.
    """

    status: str
    delivered_ok: bool


def classify_exit(exit_reason: str | None) -> ExitVerdict:
    """Classify a kernel/join ``exit_reason`` into its :class:`ExitVerdict` — the single source of truth.

    **The status default is permissive, so every refusal reason must be listed here.** An
    ``exit_reason`` this function does not recognise buckets to ``completed`` status — see SOFT-2614,
    which owns that bug — so a child the kernel STOPPED would otherwise render with a success glyph.
    (``delivered_ok`` is NOT permissive in the same way: a STOPPED reason is False regardless of the
    status bucket, which is exactly the D2 fix.)
    """
    if not exit_reason:
        return ExitVerdict(status="active", delivered_ok=False)  # still running — no result yet
    if exit_reason in {"child_timeout", "timeout", "wall_clock_timeout", "tree_timeout"}:  # h6
        # A timeout may still have produced partial-but-usable work → delivered_ok True (unchanged
        # from the pre-D2 envelope, which only ever flipped the error and stopped cases).
        return ExitVerdict(status="timeout", delivered_ok=True)
    if exit_reason in _RETRIEVABLE_STOPPED_EXIT_REASONS or exit_reason in FANOUT_STOPPED_EXIT_REASONS:
        return ExitVerdict(status="stopped", delivered_ok=False)
    if exit_reason in FANOUT_FAILED_EXIT_REASONS:
        return ExitVerdict(status="error", delivered_ok=False)
    # ``governing_brief_unresolvable`` is a LEGACY exit reason (the brief pin it came from was removed,
    # LEDGER_ONLY.md D4); it stays beside ``gate_red`` so an old row still reads as an error outcome.
    if exit_reason in {
        "child_raised",
        "gate_red",
        "governing_brief_unresolvable",
    } or exit_reason.startswith("error"):
        return ExitVerdict(status="error", delivered_ok=False)
    # Everything else buckets ``completed`` for the glyph — but the legacy cancellation reasons
    # delivered nothing usable, so their MERIT facet is False even though their lifecycle bucket is completed.
    return ExitVerdict(status="completed", delivered_ok=exit_reason not in _STOPPED_EXIT_REASONS)


def partial_result_descriptor(exit_reason: str | None, child_session_id: str | None) -> dict[str, Any] | None:
    """Describe the durable retrieval route for a known retrievable stop.

    A missing/empty child id means no durable session row exists, so claiming retrievability would
    be false even when the exit reason itself belongs to the stopped bucket.
    """
    if exit_reason not in _RETRIEVABLE_STOPPED_EXIT_REASONS or not child_session_id:
        return None
    return {
        "retrievable": True,
        "complete": False,
        "retrieval_tool": "get_delegation_result",
        "child_session_id": child_session_id,
    }


def terminal_status(exit_reason: str | None) -> str:
    """The coarse LIFECYCLE bucket for the glyph/colour/tree — ``classify_exit(...).status``.

    Glyph-ONLY. To ask whether a child produced usable work (e.g. for a result envelope's ``ok``), use
    ``classify_exit(...).delivered_ok`` — NEVER infer merit from lifecycle alone, which treats a
    cancelled child (``completed`` bucket) as a success. Kept as a named function because a dozen
    renderers (CLI glyph map, background_activity vocab, child_sessions) map exactly these five buckets.
    """
    return classify_exit(exit_reason).status


def presented_status(status: str | None, exit_reason: str | None) -> str:
    """Return the status presenters should use for a durable session row.

    Persisted ``interrupted`` is authoritative because it is recoverable failure state, not
    a successful completion. Every other persisted value keeps the existing exit-reason
    bucketing, including parked rows and legacy active/terminal shapes.

    Parameters
    ----------
    status
        Persisted ``sessions.status`` value.
    exit_reason
        Persisted outcome detail consumed by :func:`terminal_status`.

    Returns
    -------
    str
        ``interrupted`` when durable state says so, otherwise the existing coarse bucket.
    """
    if status == "interrupted":
        return "interrupted"
    return terminal_status(exit_reason)


def is_fanout_launching(status: str | None, exit_reason: str | None, fanout_state: str | None) -> bool:
    """Is this durable delegate row a fan-out child that has not started yet (plan §3.3 "Launching")?

    True only for a live (``status == 'active'``, no ``exit_reason``) row whose
    ``delegate_runtime.fanout_state`` is pre-start. It refines the ``active`` bucket of
    :func:`presented_status` and never overrides a terminal or interrupted row; legacy rows carry no
    ``fanout_state`` and are never launching.
    """
    return status == "active" and not exit_reason and fanout_state in FANOUT_LAUNCHING_STATES


def _duration_s(started_at: str | None, ended_at: str | None) -> float | None:
    """Wall-clock seconds between two timestamp strings; None if either is missing/unparseable.

    Accepts both the space-separated ``YYYY-MM-DD HH:MM:SS.ffffff+00`` form written by PG's
    ``CURRENT_TIMESTAMP`` cast and the ISO-8601 ``T`` form (``datetime.fromisoformat`` handles
    both on 3.11+).
    """
    if not started_at or not ended_at:
        return None
    try:
        delta = (datetime.fromisoformat(ended_at) - datetime.fromisoformat(started_at)).total_seconds()
    except (ValueError, TypeError):
        return None
    return max(0.0, delta)


@dataclass
class DelegationNode:
    """One session in a delegation tree (host root or a delegated child)."""

    session_id: str
    persona: str
    cost_usd: float
    tool_count: int
    status: str
    exit_reason: str | None
    iterations_used: int | None
    started_at: str | None
    ended_at: str | None
    duration_s: float | None
    depth: int
    children: list[DelegationNode] = field(default_factory=list)


def _node_from_row(db: Any, row: dict[str, Any], depth: int) -> DelegationNode:
    sid = row["id"]
    return DelegationNode(
        session_id=sid,
        persona=row.get("active_agent_id") or "?",
        cost_usd=db.session_cost_usd(sid),
        tool_count=db.session_tool_count(sid),
        status=presented_status(row.get("status"), row.get("exit_reason")),
        exit_reason=row.get("exit_reason"),
        iterations_used=row.get("iterations_used"),
        started_at=row.get("started_at"),
        ended_at=row.get("ended_at"),
        duration_s=_duration_s(row.get("started_at"), row.get("ended_at")),
        depth=depth,
    )


def build_delegation_tree(
    db: Any,
    root_session_id: str,
    *,
    since: str | None = None,
    _seen: set[str] | None = None,
    _depth: int = 0,
) -> DelegationNode | None:
    """Walk DOWN ``parent_session_id`` from the root. None if the root session doesn't exist.

    ``since`` (a ``db.now_str()`` string) narrows the tree to children with ``started_at >= since``,
    threaded through the whole recursion — the SOFT-1967 turn-scoped live panel passes the turn-start
    stamp so only children spawned this turn render. The ROOT row itself is NEVER filtered (the host
    always renders). Default ``None`` = full lineage history (the ``scigent delegation tree`` path)."""
    row = db.get_session(root_session_id)
    if row is None:
        return None
    seen = _seen if _seen is not None else set()
    node = _node_from_row(db, row, _depth)
    if root_session_id in seen or _depth >= _MAX_DEPTH:
        return node  # cycle / over-depth: emit the node but do not recurse
    seen.add(root_session_id)
    # Only follow DELEGATION edges — /fork + /detach also set parent_session_id (pure lineage) but
    # are not delegated workers, so they must not appear in the delegation tree.
    for child_row in db.list_child_sessions(root_session_id, spawn_kind="delegate", since=since):
        child = build_delegation_tree(db, child_row["id"], since=since, _seen=seen, _depth=_depth + 1)
        if child is not None:
            node.children.append(child)
    return node


def latest_delegating_session(db: Any, user_id_int: int) -> str | None:
    """Most recent session OWNED BY ``user_id_int`` that has >=1 delegated child — the CLI's default root."""
    return db.latest_session_with_children(user_id_int)


def tree_to_dict(node: DelegationNode | None) -> dict[str, Any] | None:
    """JSON-serialisable view of a tree (for ``scigent delegation tree --json``)."""
    if node is None:
        return None
    payload = {
        "session_id": node.session_id,
        "persona": node.persona,
        "cost_usd": node.cost_usd,
        "tool_count": node.tool_count,
        "status": node.status,
        "exit_reason": node.exit_reason,
        "iterations_used": node.iterations_used,
        "started_at": node.started_at,
        "ended_at": node.ended_at,
        "duration_s": node.duration_s,
        "depth": node.depth,
        "children": [tree_to_dict(c) for c in node.children],
    }
    partial_result = partial_result_descriptor(node.exit_reason, node.session_id)
    if partial_result is not None:
        payload["stop_reason"] = node.exit_reason
        payload["partial_result"] = partial_result
    return payload
