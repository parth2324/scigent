"""The static HTML share export — the ONE DB-aware module of :mod:`scigent.share`.

:func:`export_session_share_html` turns a session into one self-contained ``.html`` document: its
transcript, its delegate tree and its ledger (folded groups as ``<details>``), with no script. It
is the desktop's "Export Share…" action; the caller writes the returned bytes to a file the user
picked.

Pipeline (one call, synchronous and CPU-heavy — run it off the UI thread):

1. **Freeze** the delegate tree under the session (``StateDB.freeze_share_pin``, root-first),
   which names every member with its public label and pins ONE transcript watermark across them.
2. **Read** each member's frozen transcript (``StateDB.share_transcript_page``) under one input
   budget, and the root's ledger (``StateDB.get_ledger_view`` → ``ledger_share_snapshot``), cut at
   that watermark. The cut is by message anchor: an UNANCHORED node (no ``message_id``) is always
   kept, so one written in the milliseconds between the freeze and the ledger read is included.
3. **Redact** every member through ``build_share_snapshot`` with one shared ``aliases`` map, the
   ledger through ``redact_ledger_snapshot``, and fold every report into one.
4. **Render** with ``render_share_html`` (inline CSP, no script, refused rather than truncated over
   :data:`~scigent.share.contract.SHARE_HTML_MAX_BYTES`).

Everything here shapes the INPUT to the redaction boundary; nothing decides what leaves. The
StateDB surface it touches is exactly: ``get_user_id``, ``get_session_owner``,
``freeze_share_pin``, ``share_transcript_page``, ``get_ledger_view``, ``existing_session_ids`` and
``fork_lineage_owners``. The redaction engine (google-re2 + the identity denylist) is imported
lazily, on the first export.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scigent.share.contract import (
    SHARE_HTML_MAX_BYTES,
    RedactedLedger,
    RedactionPolicy,
    RedactionReport,
    ShareBlock,
    ShareMember,
    SharePayload,
    ShareSource,
    SnapshotPin,
    TranscriptMessage,
)
from scigent.share.identity_map import TreeNode, assign_labels
from scigent.share.render import ChildSession, ShareTooLargeError, render_share_html
from scigent.state.session_ledger import SHARE_LEDGER_MAX_NODES, LedgerShareSnapshot, ledger_share_snapshot
from scigent.state.transcript import human_text_from_stored_row, is_tool_result_row, started_at_to_epoch

if TYPE_CHECKING:
    from scigent.config import ScigentConfig
    from scigent.state.db import StateDB

logger = logging.getLogger(__name__)

__all__ = [
    "SessionShareExport",
    "ShareExportBusy",
    "ShareExportError",
    "ShareExportNotFound",
    "ShareExportRefused",
    "ShareExportTooLarge",
    "export_session_share_html",
]


# --------------------------------------------------------------------------------------
# Public result + errors
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionShareExport:
    """One finished export."""

    #: ``scigent-session-<handle>[-<YYYY-MM-DD>].html`` — see :func:`_share_filename`.
    filename: str
    #: The complete static document: no ``<script>``, CSP ``<meta>`` = ``render.SHARE_CSP``, folded
    #: ledger groups as ``<details>``; at most ``SHARE_HTML_MAX_BYTES`` UTF-8 bytes.
    html: str
    #: The WHOLE document's redaction accounting — every member plus the ledger, merged.
    report: RedactionReport


class ShareExportError(Exception):
    """An export that could not be produced. ``user_message`` is shown to the user verbatim."""

    def __init__(self, user_message: str) -> None:
        super().__init__(user_message)
        self.user_message = user_message


class ShareExportNotFound(ShareExportError):
    """The session is missing or not owned by the caller."""

    def __init__(self, user_message: str = "This session no longer exists.") -> None:
        super().__init__(user_message)


class ShareExportBusy(ShareExportError):
    """A member of the tree is mid-append (``StateDB.ShareFreezeConflict``); retry in a moment.

    The window is one append transaction wide, so exporting mid-run still works."""

    def __init__(self, user_message: str = "A turn is writing to this session; try again in a moment.") -> None:
        super().__init__(user_message)


class ShareExportRefused(ShareExportError):
    """The session's delegate tree could not be labelled (``assign_labels`` refused it)."""

    def __init__(
        self, user_message: str = "This session's tree could not be labelled, so it cannot be exported."
    ) -> None:
        super().__init__(user_message)


class ShareExportTooLarge(ShareExportError):
    """The transcript read or the rendered document is over the cap. Refused, never truncated (§7.5)."""

    def __init__(self, size_bytes: int, limit_bytes: int = SHARE_HTML_MAX_BYTES, detail: str = "") -> None:
        mib = limit_bytes / (1024 * 1024)
        super().__init__(
            f"This session is too large to export as one file ({size_bytes:,} bytes; the limit is {mib:g} MiB)."
        )
        self.size_bytes = size_bytes
        self.limit_bytes = limit_bytes
        self.detail = detail


# --------------------------------------------------------------------------------------
# Input shaping (pure)
# --------------------------------------------------------------------------------------

# The filename is reduced to the character set a label is actually drawn from: a filename is a
# shared surface that outlives the document, and not the place to trust an id.
_SHARE_FILENAME_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")

# The date half of an export filename, matched rather than sliced: an empty or malformed
# ``created_at`` must drop the date instead of naming the file after whatever the first ten
# characters happened to be.
_SHARE_FILENAME_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

#: The tool names a delegation renders a card for — ``scigent.reasoning.capture.capture_delegation``'s
#: own ``tool_name`` vocabulary, which is what the pin's ordinal counts.
_SHARE_DELEGATION_TOOLS = frozenset({"delegate_task", "delegate_parallel"})


def _share_display_name(owner: str | None) -> str:
    """The author label a shared document carries — never the raw owner email (§1.4.3).

    The email's local part: what a colleague recognises, without the domain that identifies the
    organisation to a stranger holding a leaked file. ``"local"`` (the desktop sentinel, not an
    identity at all) falls back to :class:`RedactionPolicy`'s own default.
    """
    if not owner or owner == "local":
        return "the author"
    return owner.split("@", 1)[0] or "the author"


def _share_created_at(started_at: object) -> str:
    """``sessions.started_at`` → the RFC 3339 UTC-with-``Z`` string ``ShareSource`` declares.

    Parsed through ``started_at_to_epoch`` so the column's naive-UTC convention is decoded in one
    place. Unparseable or missing degrades to ``""`` (the renderer then omits the date) — inventing
    ``now()`` would be a lie about a frozen snapshot.
    """
    epoch = started_at_to_epoch(started_at)
    if not epoch:
        return ""
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().removesuffix("+00:00") + "Z"


def _share_path_roots(config: ScigentConfig) -> tuple[str, ...]:
    """Absolute prefixes the path pass rewrites to ``<workspace>/…``.

    ``scigent_home`` (session state, skills, role files), ``artifacts_root`` (every file a run
    writes — the paths that appear in tool arguments and ledger file nodes) and the OS home dir,
    which catches ``/Users/<name>/…`` even when neither root is under it. Duplicates dropped.
    """
    roots: list[str] = []
    for root in (config.scigent_home, config.artifacts_root, Path.home()):
        text_root = str(root).rstrip("/")
        if text_root and text_root not in roots:
            roots.append(text_root)
    return tuple(roots)


def _share_active_dir_root(state_db: StateDB, root_session_id: str) -> str | None:
    """The root session's code-dev active directory (``sessions.active_dir``), or ``None``.

    Never raises: a row that cannot be read degrades to ``None``, which keeps the ordinary path
    passes (``[workspace]/…`` plus the residual backstop) rather than refusing the export."""
    try:
        row = state_db.get_session(root_session_id)
    except Exception:  # noqa: BLE001 - a missing column or row must not cost the user the export
        logger.warning("share export: could not read the active dir of %s", root_session_id, exc_info=True)
        return None
    value = (row or {}).get("active_dir")
    return value if isinstance(value, str) and value.strip() else None


def _share_message_content(content: object) -> str:
    """A transcript row's ``content`` → the string ``TranscriptMessage`` declares.

    ``TranscriptMessage.content`` is "a plain string OR a JSON-encoded block list" — the shape the
    row was STORED in — because the builder owns all block parsing. A decoded list is re-encoded
    (``ensure_ascii=False``: a RE-encode must not change the user's characters) rather than
    flattened here, which would be this module deciding which blocks survive.

    Never raises: a cell that will not serialise degrades to ``repr`` and finally to ``""``, which
    the builder skips ("drop it, do not crash the share").
    """
    if isinstance(content, str):
        return content
    for extra in ({}, {"default": repr}):
        try:
            return json.dumps(content, ensure_ascii=False, **extra)
        except (TypeError, ValueError):
            continue
    return ""


@dataclass(frozen=True)
class _ShareExportDocument:
    """One assembled export: the document, its delegate tree, and the root's ledger.

    Everything here has already been through ``scigent/share/snapshot.py``. ``payload.redaction`` is
    the WHOLE document's accounting (members + ledger, merged by ``merge_redaction_reports``).
    """

    payload: SharePayload
    children: tuple[ChildSession, ...]
    #: The ROOT session's ledger, redacted; ``None`` when it could not be read, which the document
    #: states rather than omitting the section.
    ledger: RedactedLedger | None = None
    #: ``session_messages.message_id`` per host ``ShareSource.messages`` index — the anchors the
    #: ledger's nodes link to (``#m<id>``).
    message_ids: tuple[int | None, ...] = ()


def _share_spawn_anchors(
    blocks: Sequence[ShareBlock],
    rows: Sequence[tuple[int | None, int | None]],
    members: Sequence[ShareMember],
) -> dict[str, int]:
    """member LABEL → the block index that delegate's section hangs under.

    The pin records a spawn edge as a message id; a ``SharePayload`` carries blocks.
    ``ShareBlock.source_index`` is the bridge, and ``rows`` (the transcript rows in the order they
    were handed to the builder) turns an index back into a message id.

    Anchored by TURN, not by message: ``spawn_message_id`` is the FIRST message of the delegating
    turn, while the ``delegate_task`` call is a ``tool_use`` block that frequently lands in a LATER
    message of that turn. Within the turn the candidates are the DELEGATION cards (never simply
    "the last tool card" — a turn that dispatches its specialist and keeps working ends on an
    unrelated card), and WHICH delegation is the pin's ``spawn_ordinal``.

    Fallbacks, each keeping a child attached rather than dropping it: an ordinal past the surviving
    cards takes the LAST delegation card; no delegation card takes the turn's last surviving block;
    no block at all returns nothing for that member, which keeps the renderer's trailing-section
    fallback reachable.
    """
    turn_by_index = {index: turn_id for index, (_message_id, turn_id) in enumerate(rows)}
    index_by_message = {
        int(message_id): index for index, (message_id, _turn) in enumerate(rows) if message_id is not None
    }
    anchors: dict[str, int] = {}
    for member in members:
        source_index = index_by_message.get(member.spawn_message_id or -1)
        if source_index is None:
            continue
        turn_id = turn_by_index.get(source_index)
        # A row with no turn id anchors to its own message only; grouping every such row under a
        # shared ``None`` would make one delegate's card the anchor for another's.
        in_turn = (
            {index for index, turn in turn_by_index.items() if turn == turn_id}
            if turn_id is not None
            else {source_index}
        )
        candidates = [index for index, block in enumerate(blocks) if block.source_index in in_turn]
        if not candidates:
            continue
        cards = [
            index
            for index in candidates
            if blocks[index].kind == "tool_name" and blocks[index].text in _SHARE_DELEGATION_TOOLS
        ]
        if not cards:
            anchors[member.label] = candidates[-1]
            continue
        ordinal = member.spawn_ordinal
        anchors[member.label] = cards[ordinal] if ordinal is not None and ordinal < len(cards) else cards[-1]
    return anchors


def _share_filename(payload: SharePayload) -> str:
    """``scigent-session-<handle>[-<date>].html`` — a name that says what the file is.

    The identity in the name is ``payload.session_id``, which after the pseudonym pass is the
    session's PUBLIC HANDLE (``host``), never its real id. The date (the session's own start date,
    already printed in the document header) is what makes two exports distinguishable in a
    Downloads folder; it discloses nothing the document does not.
    """
    handle = _SHARE_FILENAME_UNSAFE_RE.sub("-", payload.session_id) or "session"
    stamp = payload.created_at[:10]
    date = f"-{stamp}" if _SHARE_FILENAME_DATE_RE.fullmatch(stamp) else ""
    return f"scigent-session-{handle}{date}.html"


def _size_from_message(message: str, default: int) -> int:
    """The first byte/character count a size refusal's message names, for the user-facing error."""
    numbers = [int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", message)]
    over = [n for n in numbers if n > SHARE_HTML_MAX_BYTES]
    return over[0] if over else default


def _render(document: _ShareExportDocument) -> str:
    """Render the assembled export; the renderer's size refusal becomes :class:`ShareExportTooLarge`.

    THE WHOLE TREE, and the size cap holds over the whole of it: the renderer measures the finished
    document (host, every delegate, the root's ledger). §7.5's rule: refuse rather than truncate.
    """
    try:
        return render_share_html(
            document.payload,
            children=document.children,
            ledger=document.ledger,
            message_ids=document.message_ids,
        )
    except ShareTooLargeError as exc:
        raise ShareExportTooLarge(_size_from_message(str(exc), SHARE_HTML_MAX_BYTES + 1), detail=str(exc)) from exc


def _share_stamp(moment: datetime) -> str:
    """An instant as fixed-width RFC 3339 UTC-with-``Z`` (microseconds always six digits)."""
    utc = moment.astimezone(timezone.utc)
    return f"{utc:%Y-%m-%dT%H:%M:%S}.{utc.microsecond:06d}Z"


def _utc_now_z() -> str:
    """Now, in that format."""
    return _share_stamp(datetime.now(timezone.utc))


def _share_label_members(rows: Sequence[Mapping[str, Any]], *, root_session_id: str) -> Sequence[ShareMember]:
    """The labeller ``freeze_share_pin`` is handed — tree rows in, public handles out.

    Assigning ``host`` / ``specialist-1`` / ``specialist-1.1`` is pure and belongs to
    :mod:`scigent.share.identity_map`; a second labelling vocabulary would make the pseudonyms
    non-deterministic across exports. ``root_session_id`` is passed THROUGH rather than inferred,
    because a ``sessions`` cycle makes the inference find zero roots and raise.

    ``spawn_order`` (from lineage, never NULL) is the sibling ORDER key; ``spawn_message_id`` is only
    the child→host jump target and is legitimately ``None`` while a delegate is still running.
    """
    return list(
        assign_labels(
            [
                TreeNode(
                    session_id=row["id"],
                    parent_session_id=row["parent_session_id"],
                    persona=row["active_agent_id"],
                    title=row["title"] or "",
                    spawn_message_id=row["spawn_message_id"],
                    spawn_order=row["spawn_order"],
                )
                for row in rows
            ],
            root_session_id=root_session_id,
        ).values()
    )


# --------------------------------------------------------------------------------------
# The identity denylist (built once per config)
# --------------------------------------------------------------------------------------

_IDENTITY_LOCK = threading.Lock()
_IDENTITY_CACHE: list[tuple[object, object]] = []  # (config, denylist); identity-compared


def _share_identity(config: ScigentConfig) -> object:
    """The identity denylist for share redaction, built ONCE per config and reused.

    ``build_identity_denylist()`` is not pure — it reads ``os.environ``, the config and the DB
    password (which may reach a secrets manager) — so it is built on FIRST USE rather than per
    export and never at import. Accepted gap: a credential ROTATED after the first export of the
    process lifetime is absent from it, so only the shape/keyword rules would catch it.
    """
    with _IDENTITY_LOCK:
        for cached_config, denylist in _IDENTITY_CACHE:
            if cached_config is config:
                return denylist
        from scigent.telemetry.identity import build_identity_denylist

        denylist = build_identity_denylist(config)
        _IDENTITY_CACHE[:] = [(config, denylist)]
        return denylist


# --------------------------------------------------------------------------------------
# The export
# --------------------------------------------------------------------------------------


@dataclass
class _RootFacts:
    """The root row's title/start, captured from the freeze's own tree rows (no extra read)."""

    title: str = ""
    started_at: object = None


def _freeze(state_db: StateDB, session_id: str, caller: str, frozen_at: str) -> tuple[SnapshotPin, _RootFacts]:
    """Freeze the pin the export is taken over, refusing as the four public errors.

    The freeze scopes its walk to the caller's user id, so a tree cannot grow through a session
    belonging to someone else. Its WATERMARK is what keeps a turn that lands mid-export out of
    every member's section at once (and out of the ledger).
    """
    from scigent.state.db import ShareFreezeConflict

    owner_user_id = state_db.get_user_id(caller)
    if owner_user_id is None:
        raise ShareExportNotFound()
    root = _RootFacts()

    def _labeller(rows: Sequence[Mapping[str, Any]], *, root_session_id: str) -> Sequence[ShareMember]:
        for row in rows:
            if row["id"] == root_session_id:
                root.title = row.get("title") or ""
                root.started_at = row.get("started_at")
        return _share_label_members(rows, root_session_id=root_session_id)

    try:
        pin = state_db.freeze_share_pin(
            session_id,
            user_id_int=owner_user_id,
            frozen_at=frozen_at,
            label_members=_labeller,
        )
    except ShareFreezeConflict as exc:
        raise ShareExportBusy() from exc
    except ValueError as exc:
        logger.warning("share export refused: unlabellable tree session_id=%s: %s", session_id, exc)
        raise ShareExportRefused() from exc
    if pin is None:
        raise ShareExportNotFound()
    return pin, root


def _member_rows(
    state_db: StateDB, pin: SnapshotPin, label: str, budget: int
) -> tuple[tuple[TranscriptMessage, ...], list[tuple[int | None, int | None]], int]:
    """One member's frozen transcript → the builder's input, its row identities, and the budget.

    ``share_transcript_page`` takes a LABEL and welds the pin on, so every member is read the same
    way and bounded by the one watermark; it hands back raw rows carrying the ``id``/``turn_id`` the
    delegate anchors join on.

    The whole transcript (no window — a window would be a silent truncation). The INPUT budget is
    what the output cap cannot see: the allowlist drops the biggest inputs, so it stops as soon as
    the material read exceeds the cap and refuses. It is THREADED ACROSS MEMBERS, so a ten-member
    tree cannot read ten times the ceiling. Counted in characters, a lower bound on UTF-8 bytes.
    """
    rows, _has_more = state_db.share_transcript_page(pin, label)
    collected: list[TranscriptMessage] = []
    identities: list[tuple[int | None, int | None]] = []
    for row in rows:
        role = str(row.get("role") or "user")
        if role == "user" and not is_tool_result_row(row):
            human_text = human_text_from_stored_row(row)
            if not human_text.strip():
                continue
            text = _share_message_content(human_text)
        else:
            text = _share_message_content(row.get("content"))
        budget += len(text)
        if budget > SHARE_HTML_MAX_BYTES:
            raise ShareExportTooLarge(
                budget,
                detail=(
                    f"transcript is over the {SHARE_HTML_MAX_BYTES}-byte cap before redaction "
                    f"({budget} characters read); refused rather than truncated"
                ),
            )
        collected.append(TranscriptMessage(role=role, content=text))
        identities.append((row.get("id"), row.get("turn_id")))
    return tuple(collected), identities, budget


def _ledger_snapshot(state_db: StateDB, pin: SnapshotPin) -> LedgerShareSnapshot | None:
    """The ROOT session's ledger, cut at the pin's watermark (anchored nodes only; unanchored nodes
    are not cut — see the module docstring). Never raises: a ledger read fault
    degrades to "this export carries no ledger" rather than taking down the transcript beside it."""
    try:
        view = state_db.get_ledger_view(pin.root_session_id, limit=SHARE_LEDGER_MAX_NODES)
        return ledger_share_snapshot(view, message_watermark=pin.message_watermark)
    except Exception:  # noqa: BLE001 — degrade to "no ledger", never fail the export
        logger.warning("share ledger snapshot failed session_id=%s", pin.root_session_id, exc_info=True)
        return None


def _assemble(
    config: ScigentConfig,
    state_db: StateDB,
    session_id: str,
    *,
    caller: str,
    include_tool_results: bool,
    frozen_at: str,
) -> _ShareExportDocument:
    """Assemble the whole export: the tree, the root's ledger, and ONE report over both.

    Every byte of every member goes through ``build_share_snapshot``, one call per session and no
    other path to the renderer. What is shared ACROSS those calls is deliberate and minimal: the
    pin's ``members`` (so a session is called the same thing in every section) and one ``aliases``
    map (so a stranger the host and a delegate both mention is one ``other-session-1``). Members are
    walked in pin order (root-first), so alias numbering and the merged report are deterministic.
    """
    # Lazy: the redaction engine (google-re2 + its compiled pattern table) costs nothing until the
    # first export.
    from scigent.share.snapshot import (
        ShareSnapshotTooLarge,
        build_share_snapshot,
        merge_redaction_reports,
        redact_ledger_snapshot,
        safe_persona,
    )

    owner = state_db.get_session_owner(session_id)
    if owner is None or owner != caller:
        raise ShareExportNotFound()
    pin, root = _freeze(state_db, session_id, caller, frozen_at)
    identity = _share_identity(config)
    policy = RedactionPolicy(
        path_roots=_share_path_roots(config),
        # "local" is the desktop sentinel, not an identity — passing it as an email would have the
        # identity pass hunting for the literal string "local" in the text.
        owner_email=owner if owner != "local" else None,
        owner_display_name=_share_display_name(owner),
        # THE AUTHORS OF THE CONTENT, not whoever pressed Export: a fork is a COPY of an earlier
        # author's transcript, so the lineage is walked and every author upstream gets the same
        # reduction. The exporter's own address is dropped (it is ``owner_email`` above), as is
        # ``local``.
        inherited_emails=tuple(
            author for author in state_db.fork_lineage_owners(session_id) if author and author not in ("local", owner)
        ),
        include_tool_results=include_tool_results,
        active_dir_root=_share_active_dir_root(state_db, pin.root_session_id),
    )
    aliases: dict[str, str] = {}

    def _snapshot(source: ShareSource) -> SharePayload:
        try:
            return build_share_snapshot(
                source,
                policy,
                identity=identity,
                members=pin.members,
                # The session-id oracle: `scigent/share/` stays free of the database, and the
                # builder asks ONE `SELECT id FROM sessions WHERE id IN (…)` whether a candidate
                # 8-hex token is a real session or a git SHA.
                confirm_ids=state_db.existing_session_ids,
                aliases=aliases,
            )
        except ShareSnapshotTooLarge as exc:
            raise ShareExportTooLarge(_size_from_message(str(exc), SHARE_HTML_MAX_BYTES + 1), detail=str(exc)) from exc

    root_label = pin.label_for(session_id)
    if root_label is None:
        # A pin whose root carries no handle describes nothing this document could be ABOUT.
        raise ShareExportNotFound()
    payloads: dict[str, SharePayload] = {}
    identities: dict[str, list[tuple[int | None, int | None]]] = {}
    budget = 0
    for member in pin.members:
        messages, rows, budget = _member_rows(state_db, pin, member.label, budget)
        identities[member.label] = rows
        is_root = member.session_id == session_id
        payloads[member.label] = _snapshot(
            ShareSource(
                session_id=member.session_id,
                # Only the ROOT's title heads the document (and needs a placeholder); a delegate is
                # never titled by anybody, so it falls back to its label in the renderer.
                title=(root.title or member.title or "Untitled session") if is_root else (member.title or ""),
                # Only the root's timestamp is rendered (it is the document's date).
                created_at=_share_created_at(root.started_at) if is_root else "",
                messages=messages,
            )
        )
    payload = payloads[root_label]

    by_parent: dict[str | None, list[ShareMember]] = {}
    for member in pin.members:
        by_parent.setdefault(member.parent_label, []).append(member)

    def _tree(label: str) -> tuple[ChildSession, ...]:
        members = by_parent.get(label, [])
        # Keyed by LABEL: several delegates of one turn share one spawn edge and land on
        # DIFFERENT cards.
        anchors = _share_spawn_anchors(payloads[label].blocks, identities[label], members)
        return tuple(
            ChildSession(
                label=member.label,
                blocks=payloads[member.label].blocks,
                children=_tree(member.label),
                title=payloads[member.label].title,
                # `member.persona` is `sessions.active_agent_id` straight off the pin: it goes through
                # `safe_persona`, the boundary's second entrance, which REFUSES (None → no pill)
                # anything not shaped like a SCIGENT identifier or that a pass would change. No
                # `aliases=`: a persona that is a real session must not mint a handle into the
                # numbering of a document it is absent from.
                persona=safe_persona(
                    member.persona,
                    policy,
                    identity=identity,
                    members=pin.members,
                    confirm_ids=state_db.existing_session_ids,
                ),
                # None when the spawning turn is not in this cut; the renderer puts the section last.
                spawn_block=anchors.get(member.label),
            )
            for member in members
        )

    children = _tree(root_label)
    reports: list[tuple[str | None, RedactionReport]] = [
        (None if member.session_id == session_id else member.label, payloads[member.label].redaction)
        for member in pin.members
    ]

    ledger: RedactedLedger | None = None
    snapshot = _ledger_snapshot(state_db, pin)
    if snapshot is not None:
        ledger, ledger_report = redact_ledger_snapshot(
            snapshot,
            policy,
            identity=identity,
            members=pin.members,
            confirm_ids=state_db.existing_session_ids,
            aliases=aliases,
        )
        reports.append(("ledger", ledger_report))
    return _ShareExportDocument(
        # The report the footer prints is the WHOLE document's.
        payload=payload.model_copy(update={"redaction": merge_redaction_reports(reports)}),
        children=children,
        ledger=ledger,
        message_ids=tuple(message_id for message_id, _turn in identities[root_label]),
    )


def export_session_share_html(
    config: ScigentConfig,
    state_db: StateDB,
    session_id: str,
    *,
    caller: str = "local",
    include_tool_results: bool = False,
    now: datetime | None = None,
) -> SessionShareExport:
    """Export ``session_id`` (and its delegate tree and ledger) as one static HTML document.

    Args:
        config: Supplies the path roots the redaction rewrites and the identity denylist.
        state_db: The store (see the module docstring for the exact methods used).
        session_id: The root session to export.
        caller: The identity that must own the session (the desktop: ``"local"``).
        include_tool_results: The sharer's opt-in for tool output blocks (default off).
        now: The ``frozen_at`` stamp of the freeze; ``None`` = now (UTC).

    Returns:
        The document, its suggested filename and the merged redaction report.

    Raises:
        ShareExportNotFound: The session is missing or not owned by ``caller``.
        ShareExportBusy: A member of the tree is mid-append; retry in a moment.
        ShareExportRefused: The tree could not be labelled.
        ShareExportTooLarge: The transcript read or the rendered document is over the cap.
    """
    frozen_at = _share_stamp(now) if now is not None else _utc_now_z()
    document = _assemble(
        config,
        state_db,
        session_id,
        caller=caller,
        include_tool_results=include_tool_results,
        frozen_at=frozen_at,
    )
    html = _render(document)
    return SessionShareExport(
        filename=_share_filename(document.payload),
        html=html,
        report=document.payload.redaction,
    )
