"""Frozen contracts for the session share export (SOFT-3072).

Types only. No I/O, no DB — this module exists so the redaction/snapshot builder, the renderer and
the export (``scigent/share/export.py``) can all be built against one shape without importing each
other.

TWO HALVES, ONE FILE, divided at ``Session tree — the pin``:

* **Above the divider — the redacted document.** What leaves the machine is a ``SharePayload``
  that has ALREADY been redacted, and every byte of it went through ``build_share_snapshot``. The
  renderer never sees a raw transcript row, so a rendering bug cannot un-redact a document.
* **Below the divider — the pin.** A :class:`SnapshotPin` names the delegate tree being exported
  (real ids → public labels) and the transcript watermark the export is cut at. It is produced by
  ``StateDB.freeze_share_pin`` and consumed by the export before anything is redacted.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

_FROZEN = ConfigDict(frozen=True, extra="forbid")

# --------------------------------------------------------------------------------------
# Enums / limits
# --------------------------------------------------------------------------------------

#: Refuse rather than truncate above this. A silently-truncated share is a lie about
#: what was shared.
SHARE_HTML_MAX_BYTES = 8 * 1024 * 1024

#: Transcript block types that may cross the egress boundary, by name.
#:
#: ALLOWLIST, NEVER A DENYLIST. The transcript is persisted raw (scigent/state/db.py runs no
#: redaction pass), so it carries ``thinking`` + ``signature``, ``redacted_thinking``,
#: ``tool_use`` arguments verbatim, ``tool_result`` content recorded 1:1, and base64
#: ``image`` payloads. A denylist fails open the first time a block type is added; this
#: fails closed — an unrecognised type is dropped and counted.
#:
#: ``thinking`` is admitted for its PROSE ONLY. ``build_share_snapshot`` reads the block's
#: ``thinking`` field and never its ``signature``, which is API-replay material and does not
#: belong in a document; the prose itself is not trusted either — it goes through the same
#: secret/identity/path passes and the same session-id pseudonymiser as message text, and is
#: withheld outright on a residual absolute path. ``redacted_thinking`` stays OUT: its payload
#: is opaque encrypted bytes, so admitting it would ship noise a reader cannot read.
ALLOWED_BLOCK_TYPES = frozenset({"text", "thinking"})

#: Included only when the sharer explicitly opts in per share. Findings often live in tool
#: output, so this is a choice offered rather than a default taken.
OPT_IN_BLOCK_TYPES = frozenset({"tool_result"})

#: A tool CALL: its name and, since SOFT-3072's export-fidelity pass, its arguments.
#:
#: The arguments used to be dropped unread, and the argument for dropping them was that "that is
#: where file paths, queries and pasted secrets live in a transcript". Every word of that is true
#: and none of it distinguishes an argument from a ``text`` block, which is where file paths,
#: queries and pasted secrets ALSO live and which this boundary carries — redacted. The real
#: safety property was never "arguments do not travel"; it is "nothing travels without passing
#: every pass", and unreadability was standing in for it.
#:
#: What it cost was a document that could not explain itself. An exported step said
#: ``sys_os_read`` where the live app — the same session, rendered off live rows —
#: says ``Read dose_response.csv``, and a reader comparing a result against the steps that produced
#: it had no way to see WHICH file, WHICH query, WHICH session. The two surfaces disagreed about
#: what a step was.
#:
#: So arguments are carried through the SAME chokepoint as prose, and structurally rather than as
#: one blob — see ``snapshot.py::_redact_tool_args``: every string leaf (and every key) goes
#: through the secret, identity and path passes, the session-id pseudonymiser runs over the
#: serialised result with everything else, and a value with a residual absolute path is replaced
#: in place with ``[withheld]`` rather than silently dropped. Masks fold into the same
#: ``RedactionReport`` the export renders into the document's footer (there is no preview dialog).
#:
#: NOT the same rule as ``OPT_IN_BLOCK_TYPES`` below, and the asymmetry is deliberate rather than
#: an oversight: a tool RESULT stays behind the sharer's per-share "Include tool results" switch
#: (default off), because a result is unbounded third-party content — a whole file, a whole query
#: response — while an argument is the call the agent chose to make and is what makes the step
#: legible at all. A reader of an export therefore sees what was asked and, only if the sharer
#: said so, what came back.
TOOL_NAME_BLOCK_TYPES = frozenset({"tool_use"})


# --------------------------------------------------------------------------------------
# Redaction
# --------------------------------------------------------------------------------------


class RedactionPolicy(BaseModel):
    """Everything the snapshot builder needs to decide what leaves. Built per-share."""

    model_config = _FROZEN

    #: Absolute path prefixes rewritten to ``[workspace]/…`` — SCIGENT_HOME, the artifacts
    #: root, the OS home dir. Longest prefix wins, so order is irrelevant.
    path_roots: tuple[str, ...] = ()
    #: Owner email reduced to ``owner_display_name`` in the payload.
    owner_email: str | None = None
    owner_display_name: str = "the author"
    #: EVERY OTHER PERSON WHOSE WRITING IS IN THIS DOCUMENT, reduced to
    #: :attr:`inherited_display_name`.
    #:
    #: The identity pass used to follow the EXPORTER: ``owner_email`` is the owner of the session
    #: being exported, so a recipient who awakened a shared session and exported the fork shipped
    #: the SHARER's email unmasked, while the sharer's own export of the same prose masked it.
    #: Reproduced. Awakening copies rows — the fork's transcript is literally somebody else's
    #: writing — so the pass was stopping at exactly the moment the document stopped being about
    #: one person.
    #:
    #: The rule this field states: identity reduction follows the CONTENT'S AUTHORS, not whoever
    #: ran the export. Every session whose rows are in the document has an owner, and each of
    #: those owners is entitled to the same reduction: an export is bytes on a disk we do not
    #: control, with an audience nobody bounded.
    #:
    #: ``export_session_share_html`` fills this from the fork lineage of the session being exported
    #: (``StateDB.fork_lineage_owners``: the origin session's owner, transitively through
    #: ``forked_from``). Empty is the honest default for a session that was never forked.
    inherited_emails: tuple[str, ...] = ()
    #: What those authors are reduced TO. Deliberately not ``owner_display_name``: that name is
    #: rendered in the document's own header as the author of the export, so masking a second
    #: person to it would not reduce an identity, it would misattribute a sentence.
    inherited_display_name: str = "an earlier author"
    #: Carry redacted tool results. Off by default (§1.4.4).
    include_tool_results: bool = False
    #: The ROOT session's code-dev active directory (``sessions.active_dir``), or ``None`` for a
    #: session without one. When set, absolute paths under it ship as ``./rel`` and every other
    #: absolute path as ``<outside>/basename`` (``redact.relativize_active_dir_paths``).
    active_dir_root: str | None = None


class RedactionReport(BaseModel):
    """What the sharer approved before an export left the server.

    Not persisted anywhere: it is returned with the export (``SessionShareExport.report``) and
    rendered into the exported document's own footer, and that is its whole life. (There is no
    share row any more: hosted links and ``session_shares`` were removed.)
    """

    model_config = _FROZEN

    secrets_masked: int = 0
    identity_masked: int = 0
    paths_rewritten: int = 0
    #: reason -> how many blocks were dropped for it. Usually a block ``type`` the allowlist
    #: refused (``redacted_thinking``, ``image``); also the non-type reasons the builder must not drop
    #: silently — ``unparsable_content``, ``emptied_by_redaction``, ``empty_block``.
    blocks_dropped: dict[str, int] = Field(default_factory=dict)
    #: Blocks that survived the allowlist but still matched an absolute-path shape after
    #: rewriting, so they were withheld rather than shipped. Non-zero means the path pass
    #: missed a root — worth investigating, never worth shipping.
    blocks_withheld: int = 0
    #: Residual absolute paths masked IN PLACE (``[path withheld]``) rather than by dropping
    #: the unit that carried them. Only the title and the ledger's titles/details are treated this way —
    #: dropping the one thing the sharer asked to share would be a denial of the feature, not a
    #: safety win (see ``build_share_snapshot``). Structural because a masked title is a fact
    #: about the shared document, and a fact that lives only in free-text ``notes`` cannot be
    #: counted, compared or asserted on by the surfaces that render this report.
    spans_masked_in_place: int = 0
    #: Thinking blocks that ARE in the exported document — the ONE counter here that inventories
    #: what was included rather than what was removed. It is on this model because this model is
    #: what the export renders into the document's footer, and the model's extended thinking being
    #: in the file is the fact about an export least likely to be guessed: ``ALLOWED_BLOCK_TYPES``
    #: admits ``thinking`` deliberately, and every other line of this report is about material
    #: that left. (The desktop export has no preview: the report is logged and rendered in the footer.)
    #:
    #: Counted on EMIT, like the masking counters and for the same reason (see
    #: ``_emit_text_block``): a thinking block that was withheld or emptied is not in the
    #: document, so counting it would describe a file nobody received.
    thinking_included: int = 0
    #: Human-readable lines about the export (logged; there is no preview dialog).
    notes: tuple[str, ...] = ()

    def summary(self) -> str:
        """One line naming every counter of what redaction TOOK OUT. The document's footer.

        Every numeric field about removal appears here. A counter the report carries but that the
        footer omits makes two renderings of one report disagree
        about the same share — which is how ``identity_masked`` came to read as ``0 secrets
        masked`` in an exported file whose author's email had in fact been masked.

        :attr:`thinking_included` is deliberately NOT in this line, and that is not the same
        omission: ``scigent/share/render.py`` prints this sentence under "Redacted before export",
        and a count of what was INCLUDED read under that prefix says the opposite of what it
        means. It has its own line — :meth:`inventory` — so the two surfaces still cannot
        disagree.
        """
        return (
            f"{self.secrets_masked} secrets masked, "
            f"{self.identity_masked} identity references masked, "
            f"{self.paths_rewritten} paths rewritten, "
            f"{self.spans_masked_in_place} spans masked in place, "
            f"{sum(self.blocks_dropped.values())} blocks dropped, "
            f"{self.blocks_withheld} withheld"
        )

    def inventory(self) -> str:
        """One line naming what the document CONTAINS that a reader would not assume.

        The counterpart to :meth:`summary`, and separate from it because the footer frames that
        sentence as what redaction removed. Empty when there is nothing to declare, so a surface
        renders this line only when it says something — an export with no thinking blocks carries no
        thinking at all, and "0 thinking sections included" is a claim about a document rather
        than the absence of one.
        """
        if not self.thinking_included:
            return ""
        unit = "section" if self.thinking_included == 1 else "sections"
        return f"{self.thinking_included} thinking {unit} included"


# --------------------------------------------------------------------------------------
# Input to the builder
# --------------------------------------------------------------------------------------


class TranscriptMessage(BaseModel):
    """One ``messages`` row, as stored. The builder owns all parsing of ``content``.

    Deliberately raw: keeping the block-shape knowledge inside the redaction unit means
    the export cannot accidentally hand a renderer something unfiltered.
    """

    model_config = _FROZEN

    role: str
    #: Either a plain string (user turns) or a JSON-encoded Anthropic content-block list.
    content: str


class ShareSource(BaseModel):
    """Raw material for a snapshot. Assembled by ``share/export.py``, never rendered directly."""

    model_config = _FROZEN

    session_id: str
    title: str
    #: RFC 3339 UTC with ``Z``.
    created_at: str
    #: Transcript rows in display order.
    messages: tuple[TranscriptMessage, ...] = ()


# --------------------------------------------------------------------------------------
# Output of the builder — already redacted
# --------------------------------------------------------------------------------------


class ShareBlock(BaseModel):
    """A redacted unit of a session payload.

    ``kind`` is the RENDERING class, not the source block's type: ``thinking`` is what
    ``scigent/share/render.py`` puts behind a shut ``<details class="think">``, so a reader chooses
    to open the agent's scratch reasoning rather than having it lead the document.
    """

    model_config = _FROZEN

    role: Literal["user", "assistant"]
    kind: Literal["text", "thinking", "tool_name", "tool_result"]
    text: str
    #: A ``tool_name`` block's redacted arguments, as pretty-printed JSON — ``None`` on every
    #: other kind, and on a call whose ``input`` was absent or unparseable.
    #:
    #: A FIELD ON THE CALL rather than a fifth ``kind``, because the arguments are not a unit of
    #: the transcript: they have no role of their own, they can never appear without the call they
    #: belong to, and ``render.py::_items`` pairs a run of ``tool_name`` blocks to a run of
    #: ``tool_result`` blocks BY POSITION. A third interleaved stream would have to be excluded
    #: from that pairing by hand, which is the kind of special case that silently mispairs two
    #: parallel calls the first time one of them has no arguments.
    #:
    #: A STRING, not a dict, and that is the redaction boundary showing through: what crossed it
    #: is text that has been through every pass, and re-exposing a typed structure here would
    #: invite a caller to read ``args["path"]`` as data rather than render it as prose. It is
    #: serialised once, at the boundary, by the code that redacted it.
    tool_args: str | None = None
    #: Index of the ``ShareSource.messages`` entry this block came out of, or ``None`` for a block
    #: that has no single source row.
    #:
    #: PROVENANCE, and the only kind this payload carries. It exists because a tree export has to
    #: anchor a delegate's section to the host turn that spawned it, and the pin records that edge
    #: as a ``session_messages.message_id`` — an identifier this module deliberately does not
    #: carry. The caller assembled ``ShareSource.messages`` and therefore already knows which row
    #: sits at each index, so an index is all that is needed to join the two, and it is the only
    #: form of the answer that adds no identifier to a document that is about to leave the server.
    #:
    #: Blocks are dropped, withheld and merged by the boundary, so the mapping is many-to-one and
    #: not onto: a message that redaction emptied contributes no block at all, which is why the
    #: anchor resolves to "a block of that turn, if one survived" and falls back rather than
    #: assuming one did.
    source_index: int | None = None


class SharePersona(BaseModel):
    """A delegate's persona id that has BEEN THROUGH the egress boundary.

    A type, because a docstring was tried and did not hold. ``scigent/share/render.py``'s
    ``ChildSession.persona`` was a ``str`` whose documentation asserted it "holds no bytes that did
    not already come out of ``build_share_snapshot``"; the (since removed) web route filled it from
    ``SnapshotPin.members[].persona``, which is ``sessions.active_agent_id`` verbatim, and a persona
    carrying an org name, an absolute path, a real non-member session id and an API key reached the
    exported file with nothing run over it but ``html.escape``. A claim about provenance cannot be
    carried by prose next to a field that accepts any string; it can be carried by a type the
    renderer refuses to render without.

    Minted ONLY by :func:`scigent.share.snapshot.safe_persona`, which is the same stance
    :class:`SharePayload` takes and the same two gates ``_safe_tool_name`` applies to the other
    deployment-authored name in this document: the value LOOKS like a SCIGENT identifier, and the
    redaction passes plus the session-id pass changed nothing in it. Anything else is refused
    wholesale rather than shipped with a marker in it — a delegate section that says
    ``specialist-1`` and nothing more costs the reader a word.
    """

    model_config = _FROZEN

    value: str


class SharePayload(BaseModel):
    """The only thing the export renderer ever sees.

    Constructing one outside ``build_share_snapshot`` bypasses the egress boundary. Nothing
    stores one — an export is rendered and streamed to the caller, and a share row holds a pin
    rather than bytes.
    """

    model_config = _FROZEN

    #: The exported session's PUBLIC HANDLE (``host``), not its real id — the same vocabulary
    #: ``ShareMember.label`` uses, assigned by the same ``assign_labels``. Named ``session_id``
    #: for the field it descends from, and deliberately NOT renamed: the value changed, the
    #: shape did not. It is rendered into the document header and into the download filename,
    #: which is why it cannot be the real id (design V1 gate #2 names both surfaces).
    session_id: str
    #: Redacted.
    title: str
    created_at: str
    author: str
    blocks: tuple[ShareBlock, ...] = ()
    redaction: RedactionReport


class RedactedLedgerNode(BaseModel):
    """One ledger node that has BEEN THROUGH the egress boundary (export path only).

    Minted only by :func:`scigent.share.snapshot.redact_ledger_snapshot`, from a
    ``scigent.state.session_ledger.LedgerShareNode``. ``title`` and ``detail`` are sharer
    material (model- and tool-authored prose) and took the same secret/identity/path/pseudonym
    passes as a transcript block. Node ids are opaque 10-hex ledger handles, never session ids.
    """

    model_config = _FROZEN

    node_id: str
    parent_id: str | None = None
    folded_into: str | None = None
    kind: str
    status: str
    superseded_by: str | None = None
    title: str
    detail: str = ""
    #: The ``session_messages.message_id`` this node is anchored to, already cut at the share's
    #: watermark; the renderer links it to ``#m<id>`` only when that message is in the document.
    anchor_message_id: int | None = None
    seq: int
    #: The export-only "auto-checked" state (``LedgerShareNode.verdict``): set on active criteria,
    #: units and unfolded contracts. A closed vocabulary, not sharer prose, so it needs no pass.
    verdict: Literal["met", "unmet", "unknown", "pending"] | None = None


class RedactedLedger(BaseModel):
    """A ledger snapshot after redaction — what the export's static ledger section renders."""

    model_config = _FROZEN

    revision: int = 0
    total: int = 0
    truncated: bool = False
    #: Seq order; superseded nodes included (the renderer omits them).
    nodes: tuple[RedactedLedgerNode, ...] = ()


# --------------------------------------------------------------------------------------
# Session tree — the pin
# --------------------------------------------------------------------------------------
#
# The types above are the redacted DOCUMENT. The types below name WHAT is exported: the delegate tree
# and the transcript cut. They carry real session ids and never reach the renderer — the export
# hands the pin's ``members`` to the boundary, which substitutes each id with its label.


class ShareMember(BaseModel):
    """One session in a shared tree, and its public handle.

    ``label`` is the ONLY name the share API accepts. A caller cannot express "give me
    session <raw id>" for a session outside the tree, because there is no syntax for it —
    which turns member scoping from a filter that every endpoint must remember to apply into
    a property of the address space. That matters more than usual here: with redaction off
    there is no second line of defence behind it.
    """

    model_config = _FROZEN

    #: Real id. Server-side only — never rendered, never accepted as a parameter.
    session_id: str
    #: Public handle, derived from tree position + persona (``host``, ``specialist-1``,
    #: ``specialist-1.1``). Deterministic, so re-freezing the same tree at the same
    #: watermark yields identical labels and two exports stay diffable.
    label: str
    parent_label: str | None = None
    #: The host message whose tool call spawned this member. Host→child is derivable from the
    #: transcript; child→host is not, without a scan — so the freeze records it while it is
    #: already walking the tree, and both jump directions become O(1).
    spawn_message_id: int | None = None
    #: WHICH delegation call of that turn spawned this member, 0-based in call order.
    #:
    #: ``spawn_message_id`` addresses a TURN (it is ``MIN(message_id)`` of it), and a turn can
    #: dispatch several delegates: without this, every child of one turn anchors to the same card
    #: and "which specialist came out of which call" is not expressible at all. The freeze knows
    #: it for free — the delegation captures it already reads are one row per ``delegate_task``
    #: call, in call order — so it is recorded there rather than re-derived by a reader that has
    #: only prose to go on.
    #:
    #: ``None`` means "not knowable", never "the first one": a share published mid-run has no
    #: capture yet, and a pre-existing share row was frozen before this field existed. Consumers
    #: fall back to the turn's LAST delegation card, which is what they did before it existed.
    spawn_ordinal: int | None = None
    title: str = ""
    persona: str | None = None


class SnapshotPin(BaseModel):
    """What an export freezes: the member tree and the transcript cut.

    The root's ledger is read at export time and cut at :attr:`message_watermark`
    (``scigent.state.session_ledger.ledger_share_snapshot``); the pin itself is identity + cut only.
    """

    model_config = _FROZEN

    root_session_id: str
    members: tuple[ShareMember, ...]
    #: Max ``session_messages.message_id`` across members at freeze. Reads filter on
    #: ``message_id <= watermark``, which is a stable frozen view precisely because the
    #: transcript is append-only.
    message_watermark: int
    #: RFC 3339 UTC with ``Z``.
    frozen_at: str

    def label_for(self, session_id: str) -> str | None:
        return next((m.label for m in self.members if m.session_id == session_id), None)

    def resolve(self, label: str) -> ShareMember | None:
        """Label → member. The single place a public handle becomes a real session id."""
        return next((m for m in self.members if m.label == label), None)


__all__ = [
    "ALLOWED_BLOCK_TYPES",
    "OPT_IN_BLOCK_TYPES",
    "SHARE_HTML_MAX_BYTES",
    "TOOL_NAME_BLOCK_TYPES",
    "RedactedLedger",
    "RedactedLedgerNode",
    "RedactionPolicy",
    "RedactionReport",
    "ShareBlock",
    "ShareMember",
    "SharePayload",
    "SharePersona",
    "ShareSource",
    "SnapshotPin",
    "TranscriptMessage",
]
