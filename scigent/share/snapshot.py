"""The share/export egress chokepoint (SOFT-3072).

:func:`build_share_snapshot` is the ONLY function that turns raw session TRANSCRIPT material into
something :mod:`scigent.share.render` may see. It has two counterparts, one per remaining kind of
sharer material an export renders, and the list is exhaustive on purpose — anything a document
carries that is not on it is a string that reached the reader without crossing a boundary:

* :func:`redact_ledger_snapshot` — the session ledger frozen for the share, whose node titles and
  details are model- and tool-authored prose (and, for a file node, workspace layout);
* :func:`safe_persona` — a delegate's persona id, which is deployment-authored free text. It got
  its own entrance the hard way: the renderer took the raw ``sessions.active_agent_id`` off the pin
  and escaped it, and an org name, an absolute path, a session id and an API key all reached an
  exported file through a module documented as post-boundary by construction.

Redaction happens at freeze rather than at render, so a rendering bug cannot un-redact a document
(design §1.4.1) — nothing is stored, an export is redacted, rendered and streamed to the caller in
one request.

A TREE export is many snapshots and one document: one :func:`build_share_snapshot` call per member
sharing one ``aliases`` map, and their reports folded by :func:`merge_redaction_reports` into the
single accounting the footer and the preview dialog show.

EXPORT ONLY. The static HTML export (``scigent/share/export.py``) is the one path where session
bytes leave the machine, which is why this module is where the allowlist and the fail-closed
stances below live. (Hosted share links, which were grants over live rows, were removed.)

Two shapes of failure and the stance taken on each:

* **Malformed input** (non-JSON content, a block that is not an object, an unrecognised block
  type, an unexpected role) never raises. A crash here is a denial of the feature for every
  share; a leak is worse than both. So malformed material is DROPPED and COUNTED, and the
  count is visible to the sharer in the preview before anything is published.
* **Contract violations and refusals** raise, because they are caller bugs or explicit design
  refusals rather than data the boundary should absorb: a payload over :data:`SHARE_HTML_MAX_BYTES`
  (:class:`ShareSnapshotTooLarge` — "refuse rather than truncate", design §7.5).

THREE PASSES, IN THIS ORDER. Secrets/identity/paths (``redact.py``) run per string as the
material is collected; the session-id pseudonym pass (``identity_map.py``) runs LAST, over the
frozen document. The order is load-bearing and not a preference: the path pass rewrites
``/Users/x/.scigent_v2/TARASessions/<id>/out.csv`` to ``[workspace]/TARASessions/<id>/out.csv`` and
never touches trailing segments, so an ids-first order ships the raw id in a surviving path
segment — which is exactly how the export leaked ids while the share-link path did not.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, MutableMapping
from typing import TYPE_CHECKING, Any

from scigent.share.contract import (
    ALLOWED_BLOCK_TYPES,
    OPT_IN_BLOCK_TYPES,
    SHARE_HTML_MAX_BYTES,
    TOOL_NAME_BLOCK_TYPES,
    RedactedLedger,
    RedactedLedgerNode,
    RedactionPolicy,
    RedactionReport,
    ShareBlock,
    SharePayload,
    SharePersona,
    ShareSource,
    TranscriptMessage,
)
from scigent.share.identity_map import TreeNode, assign_labels, pseudonymise
from scigent.share.redact import redact_text
from scigent.state.transcript import strip_skill_manuals
from scigent.telemetry.identity import build_identity_denylist

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from typing import Protocol

    from scigent.share.contract import ShareMember
    from scigent.share.redact import TextRedaction
    from scigent.state.session_ledger import LedgerShareSnapshot

    class _Identity(Protocol):
        entries: tuple[tuple[str, str], ...]

    #: The injected session-id oracle: candidate tokens in, the subset that are REAL sessions
    #: out. Backed by ``StateDB.existing_session_ids`` at the route; a plain function in tests.
    ConfirmIds = Callable[[frozenset[str]], Iterable[str]]
    Members = Mapping[str, ShareMember] | Iterable[ShareMember]


#: Roles that may appear on a shared block. Anything else (``system``, a future role) is
#: dropped rather than coerced to ``user`` — misattributing a message is its own kind of leak.
_ROLES = {"user": "user", "assistant": "assistant"}

#: A tool NAME is gated on SHAPE, which is a different stance from the one its arguments get and
#: the difference is the point. Arguments are ordinary session content and are REDACTED
#: (:func:`_redact_tool_args`); a name is deployment-authored vocabulary, so a name that needed
#: redacting is a name that was never a tool name, and it is refused instead.
#:
#: The name is validated as a WHOLE rather than repaired character by character: a name that
#: matches is shipped, and anything that does not is replaced outright. Substituting per
#: character would have preserved the
#: shape of whatever was in the field — ``/Users/x/private-merger/run.py`` becoming
#: ``_Users_x_private-merger_`` still carries the OS username and the project name, which is
#: precisely what the path pass exists to remove.
#:
#: The charset is deliberately NARROWER than "looks like an identifier". It admits exactly
#: what SCIGENT's own tool names use — registry names (``run_python``), the bio-tools ``ct__``
#: namespace, and the SDK's ``mcp__<server>__<tool>`` composition — and no more. ``.`` and
#: ``:`` are excluded because they are the punctuation of a SERVER-QUALIFIED name
#: (``acme_oncology.internal:merger_dd``): MCP server names are user-configured free text, so
#: a dotted/colon'd name is the one shape here that is not a SCIGENT identifier at all, and it
#: carries whatever the org called its server. Fail closed on it — a pill reading ``tool``
#: costs the reader a name; the alternative ships an org's internal vocabulary.
_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")
_TOOL_NAME_MAX = 80
_TOOL_NAME_FALLBACK = "tool"

#: The OTHER deployment-authored name in an exported document: a delegate's persona id
#: (``sessions.active_agent_id``). Same charset and the same whole-or-nothing stance as a tool
#: name, for the same reason — a persona id is written by whoever configured the deployment, and
#: ``ScigentGateway._effective_persona``'s delegate branch returns the stored value unchanged, so an
#: unregistered or org-named persona reaches this function verbatim.
#:
#: SHORTER than a tool name's 80. A persona id is a single identifier (``scigent_host``, ``librarian``,
#: ``delegate_worker``); nothing legitimate is near this bound, while the shapes that are
#: (an API key, a sentence, a path) are all long. Over-length is REFUSED rather than truncated:
#: the head of an org name is still an org name, which is the argument ``_safe_tool_name`` makes
#: about repairing a name character by character.
_PERSONA_RE = re.compile(r"[A-Za-z0-9_-]+")
_PERSONA_MAX = 40

#: Bound the report's ``blocks_dropped`` dict: block ``type`` is attacker-influenceable in
#: principle (it is whatever was persisted), and an unbounded key space would let a transcript
#: grow the stored JSONB report without limit.
_DROP_KEY_MAX_LEN = 40
_DROP_KEY_MAX_DISTINCT = 32
_DROP_KEY_OVERFLOW = "other"

#: A persisted content-block LIST always serialises as ``[{…}``. Requiring the brace is what
#: separates a block list from ordinary prose that happens to open with a bracket — a citation
#: (``[1] Smith et al. 2024 …``) or a tag (``[urgent] please summarise …``), both routine in
#: research chat, and both of which were previously dropped wholesale.
_BLOCK_LIST_RE = re.compile(r"\[\s*\{")

#: A single serialised block that is TRUNCATED, and so cannot be recognised by parsing it.
#: Persisted content originates as API JSON, where a block's ``type`` comes first and survives
#: a ``json.loads``/``json.dumps`` round trip in place — so a value opening this way is block
#: material even when the rest of it never arrived, and half of an image block is still an
#: image block's bytes. A value that parses is classified by its parsed shape instead, which
#: does not depend on key order.
_BLOCK_DICT_RE = re.compile(r"\{\s*\"type\"\s*:")


class ShareSnapshotTooLarge(ValueError):
    """The frozen payload exceeds ``SHARE_HTML_MAX_BYTES``. Refused, never truncated."""


def _drop_key(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return "unknown"
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", raw.strip())[:_DROP_KEY_MAX_LEN]
    return key or "unknown"


def _safe_tool_name(raw: object, acc: _Accumulator) -> str:
    """Return a tool name that is safe to ship, or ``"tool"``.

    Two gates, because a shape check alone is not a content check. The shape gate
    (:data:`_TOOL_NAME_RE`) says the name is a SCIGENT-style identifier. The second gate runs the
    same text passes every other shipped string goes through and demands they change NOTHING:
    a name is only carried if it contained no secret, no identity-denylist literal and no
    owner email. Tool names reach us from persisted ``tool_use`` blocks and are therefore only
    as trustworthy as whatever configured the tool, so "the registry produced it" is not a
    provenance we can assert here.

    A failing name is replaced WHOLESALE rather than shipped with a ``[REDACTED:…]`` marker
    embedded in it, and nothing is folded into the report: no masked span reaches the document,
    so claiming one would be the same over-count this unit fixes elsewhere. The substitution is
    not silent — the sharer sees a ``tool`` pill in the preview, which is the document itself.
    """
    if not isinstance(raw, str):
        return _TOOL_NAME_FALLBACK
    name = raw.strip()
    if not _TOOL_NAME_RE.fullmatch(name):
        return _TOOL_NAME_FALLBACK
    name = name[:_TOOL_NAME_MAX]
    result = acc.scratch(name)
    if result.text != name or result.residual_paths or result.redaction_error:
        return _TOOL_NAME_FALLBACK
    return name


class _Accumulator:
    """Running redaction tallies for one snapshot build."""

    def __init__(self, policy: RedactionPolicy, identity: _Identity | None) -> None:
        self._policy = policy
        self._identity = identity
        self.secrets_masked = 0
        self.identity_masked = 0
        self.paths_rewritten = 0
        self.blocks_dropped: dict[str, int] = {}
        self.blocks_withheld = 0
        self.residual_masked = 0
        self.thinking_included = 0
        self.redaction_errors = 0
        self.notes: list[str] = []

    def scratch(self, text: str) -> TextRedaction:
        """Redact one string WITHOUT touching the tallies.

        The report is the basis on which a human approves egress, so what it counts must be
        what the shared document contains. A block that is withheld, or that redaction empties,
        ships nothing — and "1 secret masked" about text nobody will ever read is not a smaller
        claim than the truth, it is a different one. Callers therefore redact into a scratch
        result first and :meth:`fold` it only once the text is actually emitted.
        """
        return redact_text(text, self._policy, identity=self._identity)

    def fold(self, result: TextRedaction) -> None:
        """Fold a scratch result's counters in. Call ONLY when its text is in the payload."""
        self.secrets_masked += result.secrets_masked
        self.identity_masked += result.identity_masked
        self.paths_rewritten += result.paths_rewritten
        if result.redaction_error:
            self.redaction_errors += 1

    def redact(self, text: str) -> tuple[str, int]:
        """Redact one string that is CERTAIN to ship, folding its counters in.

        For the title and the ledger strings, which are masked in place rather than dropped, so
        the redacted text always reaches the payload. Returns (text, residual_paths).
        """
        result = self.scratch(text)
        self.fold(result)
        return result.text, result.residual_paths

    def drop(self, kind: object, count: int = 1) -> None:
        key = _drop_key(kind)
        if key not in self.blocks_dropped and len(self.blocks_dropped) >= _DROP_KEY_MAX_DISTINCT:
            key = _DROP_KEY_OVERFLOW
        self.blocks_dropped[key] = self.blocks_dropped.get(key, 0) + count

    def report(self) -> RedactionReport:
        notes = list(self.notes)
        if self.redaction_errors:
            notes.append(
                f"{self.redaction_errors} block(s) withheld by the secret pass after an internal "
                "error (fail-closed); their contents were replaced, not shipped"
            )
        if self.residual_masked:
            notes.append(
                f"{self.residual_masked} residual absolute path(s) masked in place — the policy's "
                "path_roots missed a root; worth investigating"
            )
        if self.blocks_withheld:
            notes.append(f"{self.blocks_withheld} block(s) withheld: an absolute path survived the rewrite")
        dropped_total = sum(self.blocks_dropped.values())
        if dropped_total:
            detail = ", ".join(f"{k}={v}" for k, v in sorted(self.blocks_dropped.items()))
            notes.append(f"{dropped_total} block(s) dropped ({detail})")
        if not self._policy.include_tool_results and "tool_result" in self.blocks_dropped:
            notes.append("tool results were excluded (include_tool_results=False)")
        return RedactionReport(
            secrets_masked=self.secrets_masked,
            identity_masked=self.identity_masked,
            paths_rewritten=self.paths_rewritten,
            blocks_dropped=dict(self.blocks_dropped),
            blocks_withheld=self.blocks_withheld,
            spans_masked_in_place=self.residual_masked,
            thinking_included=self.thinking_included,
            notes=tuple(notes),
        )


def _parse_content(content: object, acc: _Accumulator) -> list[dict[str, Any]] | str | None:
    """Classify a stored ``content`` field as plain text or serialised Anthropic block(s).

    Two serialised shapes reach here, because ``_decode_db_content`` (scigent/kernel/agent.py)
    decodes a persisted cell to a LIST or a DICT and a caller that re-encodes what it got can
    hand us either:

    * ``[{…}]`` — a block list. Parsed, then filtered by the allowlist.
    * ``{"type": …}`` — ONE block. Dropped and counted under its own type. Waving it through
      as text is how an ``image`` block, base64 payload and all, was observed crossing the
      boundary as a ``text`` block with an empty ``blocks_dropped`` report: the allowlist never
      saw it. It is not re-entered into the block path because the shape is anomalous — the
      writer that produced it is not the one this unit's contract describes, and the cheap
      correct answer to material of unknown provenance is not to ship it.

    Everything else is TEXT. The bracket alone is not evidence of a block list: ``[1] Smith et
    al. 2024 shows the effect.`` and ``[urgent] please summarise the trial`` are ordinary
    research turns, and requiring the ``{`` that a serialised list always carries is what stops
    the boundary from eating them. When a value DOES declare itself block-shaped and then fails
    to parse, it is dropped rather than shipped as text — half of a truncated
    ``[{"type":"thinking",…`` is still the thinking it was, verbatim.
    """
    if not isinstance(content, str):
        acc.drop("non_string_content")
        return None
    stripped = content.lstrip()
    if _BLOCK_LIST_RE.match(stripped):
        try:
            parsed = json.loads(stripped)
        except Exception:  # noqa: BLE001 — malformed persisted row; fail closed, never raise
            acc.drop("unparsable_content")
            return None
        if not isinstance(parsed, list):
            acc.drop("unparsable_content")
            return None
        return [b for b in parsed if _keep_entry(b, acc)]
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except Exception:  # noqa: BLE001 — malformed persisted row; fail closed, never raise
            # Unparsable. Only a value that DECLARES itself a block is dropped: a truncated
            # block is still block material, while an arbitrary malformed JSON fragment a user
            # pasted into chat is just their turn, and eating it is the D3 damage in a new hat.
            if _BLOCK_DICT_RE.match(stripped):
                acc.drop("unparsable_content")
                return None
            return content
        if isinstance(parsed, dict) and "type" in parsed:
            acc.drop(parsed.get("type"))
            return None
    return content


def _keep_entry(entry: object, acc: _Accumulator) -> bool:
    if isinstance(entry, dict):
        return True
    acc.drop("non_object_block")
    return False


def _tool_result_text(block: dict[str, Any], acc: _Accumulator) -> str:
    """Flatten a ``tool_result`` block to text, dropping any nested non-text block.

    ``content`` is recorded 1:1 from the tool (agent.py:3641-3652) and is either a string or a
    list of nested blocks — which can include base64 ``image`` payloads. Only nested ``text``
    survives; anything else is dropped and counted under ``tool_result.<type>``.

    A gate-delivered governing manual (SOFT-3395) is stripped, for the same reason the web items
    projection strips it: it is model context, not transcript content a sharer meant to publish.
    This reader is INDEPENDENT of ``session_host/frames.py`` — it reaches the same persisted
    blocks by a different path, so it needs the strip in its own right, and it only ever sees them
    when the sharer opted into ``include_tool_results``.
    """
    content = block.get("content")
    if isinstance(content, str):
        return strip_skill_manuals(content)
    if not isinstance(content, list):
        if content is not None:
            acc.drop("tool_result.unknown_content")
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
            parts.append(item["text"])
        else:
            kind = item.get("type") if isinstance(item, dict) else None
            acc.drop(f"tool_result.{_drop_key(kind)}")
    return strip_skill_manuals("\n".join(parts))


def _emit_text_block(
    blocks: list[ShareBlock],
    acc: _Accumulator,
    *,
    role: str,
    kind: str,
    text: str,
    source_index: int,
) -> None:
    """Redact one block's text and either emit it or withhold it.

    Withholding on a residual absolute path is the fail-closed half of §1.4.3: the block is
    dropped entirely rather than shipped with a masked span, because at session granularity a
    dropped turn is cheap and a leaked home directory is not.

    Neither non-emitting path is silent, and neither pays into the masking counters. A withheld
    block is counted in ``blocks_withheld``; a block that redaction emptied is counted in
    ``blocks_dropped`` (content vanished, and a vanished block the report does not mention is a
    report that overstates what the recipient can see). The counters fold only on emit —
    otherwise "1 secret masked" describes text that is not in the document.

    ``thinking_included`` is counted on the same line and by the same rule, in the other
    direction: it is an INVENTORY of what the recipient can read, so a thinking block that was
    withheld or emptied above must not appear in it. Counting it where the block type is decided
    (``_session_blocks``) would have counted the ones that never shipped.
    """
    result = acc.scratch(text)
    if result.residual_paths:
        acc.blocks_withheld += 1
        return
    if not result.text.strip():
        # Distinguished on purpose: the first is content this boundary consumed, the second is
        # a block that carried nothing to begin with (a stray empty ``text`` block).
        acc.drop("emptied_by_redaction" if text.strip() else "empty_block")
        return
    acc.fold(result)
    if kind == "thinking":
        acc.thinking_included += 1
    blocks.append(ShareBlock(role=role, kind=kind, text=result.text, source_index=source_index))  # type: ignore[arg-type]


#: What a value that could not be made safe is replaced with, in the arguments JSON.
#:
#: The same fail-closed rule ``_emit_text_block`` applies to a whole block, at the granularity an
#: argument dict allows. A block is dropped outright there because at session granularity a lost
#: turn is cheap; here the unit is one VALUE in a structure whose other values are the reason the
#: step is legible, so the residual value is replaced and its siblings survive. Visible on
#: purpose: a reader who sees ``"path": "[withheld]"`` knows the export declined to carry
#: something, which a key that had silently vanished from the JSON would not tell them.
TOOL_ARG_WITHHELD = "[withheld]"

#: Ceiling on the serialised arguments carried per call.
#:
#: Arguments are model-authored and unbounded — a ``sys_os_write`` call carries the whole file it
#: is writing. The document-level cap (``SHARE_HTML_MAX_BYTES``) would catch a transcript of those
#: and refuse the export outright, which turns "one enormous call" into "no export at all". This
#: bounds the per-call contribution instead, and the truncation SAYS SO in the JSON rather than
#: ending mid-value, because a silently half-printed argument is the same lie as a truncated
#: share.
TOOL_ARGS_MAX_CHARS = 4096


def _redact_tool_args(raw: object, acc: _Accumulator) -> str | None:
    """Redact a tool call's ``input`` STRUCTURALLY and return it as pretty JSON.

    Walked rather than stringified-and-redacted for two reasons that pull the same way. A blob
    pass would have to run over JSON syntax, so a mask landing across a quote or a brace produces
    text that is no longer JSON — and the whole point of carrying arguments is that a reader sees
    the call the agent made, which means seeing its shape. Walking also gives the withholding rule
    somewhere to stand: a residual absolute path can be replaced at the VALUE it appeared in,
    leaving its siblings intact.

    WHAT GOES THROUGH THE PASSES, stated per position because they are not the same:

    * **String values** — the whole point. Same ``acc.scratch``/``acc.fold`` chokepoint as message
      text, so the secret, identity and path passes all run and every mask lands in the report the
      sharer approves in the preview dialog.
    * **Keys** — also strings, and also redacted. A key is normally a parameter name out of a tool
      schema and comes back unchanged; the case that matters is the dict whose keys are data (an
      environment block, a header map), where a secret in a key is exactly as much of a leak as a
      secret in a value. A key the passes rewrite stays a valid JSON key, so the cost of being
      wrong here is a slightly odd-looking name, and the cost of the opposite is a shipped secret.
    * **Numbers, booleans and null** — passed through UNCHANGED, and this is the judgement call to
      argue rather than the obvious one. A number CAN be an identifier, and nothing here would
      catch it. What makes that acceptable is the shape of the identifiers this system actually
      mints: a session id is ``uuid4().hex[:8]``, a handle is text, a secret is a keyed string —
      every identifier the pseudonymiser and the secret pass know how to confirm is a STRING, and
      each arrives in JSON as one. Coercing numbers to strings to scan them would mangle every
      ordinary ``limit: 50`` and still not tell a row id from a row count. The residual risk is a
      deployment that puts a sensitive integer in an argument, and it is stated here rather than
      papered over.

    Returns ``None`` when there is nothing to carry — no ``input``, an empty dict, or a value that
    is not a JSON object — so the renderer shows a call with no parameters panel rather than an
    empty one.
    """
    if not isinstance(raw, dict) or not raw:
        return None

    def walk(value: object) -> object:
        if isinstance(value, str):
            result = acc.scratch(value)
            if result.residual_paths:
                # Counted where a masked-in-place span is counted, NOT in ``blocks_withheld``:
                # nothing was dropped from the document, and that field has to keep meaning
                # "blocks that are not in the file at all" or the footer's arithmetic stops
                # describing the file. ``acc.report()`` turns this into the note that names it.
                acc.residual_masked += 1
                return TOOL_ARG_WITHHELD
            acc.fold(result)
            return result.text
        if isinstance(value, dict):
            return {str(walk(str(k))): walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(item) for item in value]
        return value

    try:
        # ``default=str`` because a persisted ``input`` has been through JSON already on the way
        # in, but this function is reachable from a caller that hands it live objects; a
        # TypeError here would drop a whole call's arguments over one exotic leaf.
        rendered = json.dumps(walk(raw), indent=2, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        acc.drop("unserialisable_tool_args")
        return None
    if len(rendered) > TOOL_ARGS_MAX_CHARS:
        acc.drop("oversize_tool_args")
        kept = rendered[:TOOL_ARGS_MAX_CHARS]
        return f"{kept}\n… {len(rendered) - TOOL_ARGS_MAX_CHARS} more characters not carried"
    return rendered


def _session_blocks(
    messages: tuple[TranscriptMessage, ...],
    policy: RedactionPolicy,
    acc: _Accumulator,
) -> tuple[ShareBlock, ...]:
    blocks: list[ShareBlock] = []
    # ``index`` is recorded on every block this loop emits (``ShareBlock.source_index``): it is the
    # only provenance the payload carries, and the tree export's anchor join is what needs it.
    for index, message in enumerate(messages):
        role = _ROLES.get(getattr(message, "role", "") or "")
        if role is None:
            acc.drop("unsupported_role")
            continue
        parsed = _parse_content(getattr(message, "content", None), acc)
        if parsed is None:
            continue
        if isinstance(parsed, str):
            _emit_text_block(blocks, acc, role=role, kind="text", text=parsed, source_index=index)
            continue
        for block in parsed:
            btype = block.get("type")
            if not isinstance(btype, str):
                acc.drop("untyped_block")
                continue
            if btype in ALLOWED_BLOCK_TYPES:
                # The allowlist admits two block types whose prose lives under DIFFERENT keys:
                # ``text`` on a text block, ``thinking`` on a thinking block. Reading ``text``
                # off a thinking block would silently yield None → "malformed_text" → the block
                # dropped, i.e. the allowlist widened and nothing shipped. The ``signature`` on
                # a thinking block is not read here or anywhere below: it is API-replay
                # material, and no ShareBlock has a field it could land in.
                is_thinking = btype == "thinking"
                text = block.get("thinking") if is_thinking else block.get("text")
                if not isinstance(text, str):
                    acc.drop("malformed_text")
                    continue
                # SAME chokepoint as message text — secrets/identity/paths run here, and the
                # session-id pseudonymiser runs over every emitted block back in
                # ``build_share_snapshot``. A newly-admitted type that took its own route to
                # the payload would be a leak on the one path that leaves the server.
                _emit_text_block(
                    blocks,
                    acc,
                    role=role,
                    kind="thinking" if is_thinking else "text",
                    text=text,
                    source_index=index,
                )
            elif btype in TOOL_NAME_BLOCK_TYPES:
                # NAME AND ARGUMENTS, through two DIFFERENT gates, because they are two different
                # kinds of string. The name is deployment-authored vocabulary and is gated on
                # SHAPE — it must look like a SCIGENT identifier and survive the text passes
                # untouched, or it is refused (``_safe_tool_name``); a name that needed redacting
                # is a name that was never a tool name. The arguments are ordinary session content
                # like message text, so they are REDACTED rather than refused
                # (``_redact_tool_args``) — refusing them would drop the step's whole meaning over
                # a masked path.
                name = _safe_tool_name(block.get("name"), acc)
                blocks.append(
                    ShareBlock(  # type: ignore[arg-type]
                        role=role,
                        kind="tool_name",
                        text=name,
                        tool_args=_redact_tool_args(block.get("input"), acc),
                        source_index=index,
                    )
                )
            elif btype in OPT_IN_BLOCK_TYPES:
                if not policy.include_tool_results:
                    acc.drop(btype)
                    continue
                _emit_text_block(
                    blocks,
                    acc,
                    role=role,
                    kind="tool_result",
                    text=_tool_result_text(block, acc),
                    source_index=index,
                )
            else:
                # redacted_thinking / image / ANYTHING UNRECOGNISED. An allowlist fails closed
                # the first time a block type is added; a denylist would not.
                #
                # ``redacted_thinking`` lands here BY DESIGN, not by omission: its ``data`` is
                # opaque encrypted API material, so there is no reading of it that is prose. It
                # is dropped and COUNTED (``blocks_dropped["redacted_thinking"]``), which is the
                # honest answer — the footer tells the reader something was there and that it
                # was not shippable, instead of pasting base64 into the thinking panel.
                acc.drop(btype)
    return tuple(blocks)


def _payload_bytes(payload: SharePayload) -> int:
    total = sum(len(b.text.encode("utf-8", "replace")) for b in payload.blocks)
    # Arguments are payload bytes like any other. Counting only ``text`` here would let the floor
    # check pass a snapshot whose real weight is in its parameters panels.
    total += sum(len(b.tool_args.encode("utf-8", "replace")) for b in payload.blocks if b.tool_args)
    return total


def _no_oracle(_candidates: frozenset[str]) -> frozenset[str]:
    """The default oracle: confirms nothing.

    With no oracle the pass still substitutes every KNOWN member id — those are exact literals
    and need nobody's confirmation — and leaves every other id-shaped token alone. So the default
    UNDER-masks a non-member session and can never over-mask innocent text, which is the same
    direction ``StateDB.existing_session_ids`` documents for a narrowed oracle. Production passes
    the real one; this exists so a caller without a database (a unit test, a script) still gets
    the half of the guarantee that does not need one, rather than silently getting neither.
    """
    return frozenset()


class _Pseudonymiser:
    """The session-id pass, run over a WHOLE document rather than a string at a time.

    Two phases, for one reason: :func:`~scigent.share.identity_map.pseudonymise` asks its oracle
    once per call, and a document is many strings. Asking per string would put one
    ``SELECT … WHERE id IN (…)`` on the egress path per block that happens to contain a git SHA.

    * :meth:`collect` scans each string with a RECORDING oracle that confirms nothing, so the
      whole document's candidate set is known before the database is touched;
    * :meth:`resolve` asks once, for everything;
    * :meth:`apply` re-runs the substitution against that answer, threading ONE ``aliases`` dict
      so a non-member session is ``other-session-1`` in the title and in every block that mentions
      it, numbered in document order instead of restarting at 1 per string.

    The oracle is NOT wrapped in a try/except. If it raises, the export fails — the material was
    already read from the same database, so an oracle that cannot answer means the request was
    going to fail anyway, and "ship ids nobody vouched for" is not the better failure.
    """

    def __init__(
        self,
        members: Mapping[str, ShareMember],
        confirm_ids: ConfirmIds,
        aliases: MutableMapping[str, str] | None = None,
    ) -> None:
        self._members = members
        self._confirm_ids = confirm_ids
        self._candidates: set[str] = set()
        self._confirmed: frozenset[str] = frozenset()
        # Threaded in by a TREE export, which builds one snapshot per member and must give a
        # mentioned stranger ONE handle across the whole document. Left to itself each member
        # would restart at ``other-session-1``, so the same outsider would be a different session
        # in every section — the numbering would look like information and be noise.
        self._aliases: MutableMapping[str, str] = {} if aliases is None else aliases
        #: Every real id that occurred anywhere in the document -> what it became.
        self.applied: dict[str, str] = {}

    def _record(self, candidates: frozenset[str]) -> frozenset[str]:
        self._candidates |= set(candidates)
        return frozenset()

    def _lookup(self, candidates: frozenset[str]) -> frozenset[str]:
        return self._confirmed & candidates

    def collect(self, text: str) -> None:
        pseudonymise(text, members=self._members, confirm_ids=self._record)

    def resolve(self) -> None:
        if self._candidates:
            self._confirmed = frozenset(self._confirm_ids(frozenset(self._candidates)))

    def apply(self, text: str) -> str:
        rewritten, applied = pseudonymise(
            text,
            members=self._members,
            confirm_ids=self._lookup,
            aliases=self._aliases,
        )
        self.applied.update(applied)
        return rewritten

    def label_for(self, session_id: str) -> str:
        """The document's own handle for *session_id*. Members only — this is a map lookup, and a
        member is exactly what the id of the session being exported is."""
        member = self._members.get(session_id)
        if member is None:  # pragma: no cover - build_share_snapshot always labels its own source
            return session_id
        self.applied[session_id] = member.label
        return member.label


def _member_map(members: Members) -> dict[str, ShareMember]:
    """Normalise to a dict keyed by real id.

    ``pseudonymise`` re-reads ``members`` on every call, so handing it a generator would work
    once and then silently stop substituting. Materialising here makes that unrepresentable.
    """
    values = members.values() if isinstance(members, Mapping) else members
    return {m.session_id: m for m in values}


def _identity_from_env() -> _Identity | None:
    """Build the identity denylist. Documented never to raise; wrapped anyway — an exception
    on the egress path would take the whole feature down for a telemetry concern."""
    try:
        return build_identity_denylist()
    except Exception:  # noqa: BLE001 - pragma: no cover - build_identity_denylist is fully guarded
        return None


def build_share_snapshot(
    source: ShareSource,
    policy: RedactionPolicy,
    *,
    identity: _Identity | None = None,
    members: Members | None = None,
    confirm_ids: ConfirmIds | None = None,
    aliases: MutableMapping[str, str] | None = None,
) -> SharePayload:
    """Freeze *source* into an already-redacted, already-pseudonymised :class:`SharePayload`.

    Every byte that leaves in an export passes through here. Callers never construct a
    ``SharePayload`` themselves — doing so bypasses the egress boundary.

    WHAT A TRANSCRIPT BLOCK BECOMES, and the one line of it that changed: ``text`` and ``thinking``
    are redacted prose; a ``tool_use`` becomes a shape-gated NAME plus its REDACTED ARGUMENTS
    (:func:`_redact_tool_args`); a ``tool_result`` is carried only when the sharer opted in; every
    other type is dropped and counted. Arguments used to be read off the wire and thrown away, and
    the reason given was that they are where paths, queries and secrets live — which is equally
    true of the ``text`` blocks this function has always carried, redacted. What that policy really
    bought was an export whose steps said ``sys_os_read`` where the live app, rendering the same
    session, says ``Read dose_response.csv``. The safety property is that nothing leaves without
    crossing every pass, and arguments now cross them like everything else: structurally, string by
    string, with each mask folded into the report the sharer approves before pressing Download, and
    with a value that cannot be made safe replaced by ``[withheld]`` in plain sight.

    Arguments and results are therefore governed DIFFERENTLY, on purpose: arguments are
    unconditional, results stay behind ``policy.include_tool_results``. An argument is the call the
    agent chose to make, and it is short and it is what makes a step legible; a result is unbounded
    third-party content the sharer may not have read. Nothing here changes that switch.

    ``identity``: the denylist of SCIGENT's own live secret literals. ``None`` (the default)
    builds it from the environment via
    :func:`scigent.telemetry.identity.build_identity_denylist`; pass an explicit
    ``SecretIdentity(entries=())`` to run the shape-only pass (tests, or a caller that has
    already built one and wants to avoid re-reading the environment per share).

    ``members``: the shared tree's public handles, as :func:`~scigent.share.identity_map.assign_labels`
    produces them. ``None`` (the default) labels the exported session ALONE, which makes it
    ``host`` — an export is one session today, and the tree export is a unit of its own that will
    pass the pin's members here instead. Reusing ``assign_labels`` rather than hand-rolling
    ``{id: "host"}`` is what keeps the transcript and the ledger of one export speaking one
    vocabulary: a session that is ``specialist-1`` in one is ``specialist-1`` in the other.

    ``confirm_ids``: the session-id oracle (see :func:`_no_oracle` for what its absence costs).
    Injected rather than imported because everything under ``scigent/share/`` stays free of the
    database; ``scigent/share/export.py`` backs it with ``StateDB.existing_session_ids``.

    ``aliases``: the ``other-session-N`` numbering, threaded across calls. A TREE export freezes one
    snapshot per member and renders them into ONE file, so the same dict is passed to every member —
    otherwise a stranger the host and a delegate both mention is ``other-session-1`` in two different
    sections and the reader has no way to know it is one session. Members never go through it (they
    are named by ``members``), so an alias map cannot rename a member.

    Raises :class:`ShareSnapshotTooLarge` above :data:`SHARE_HTML_MAX_BYTES`.
    """
    if identity is None:
        identity = _identity_from_env()
    if members is None:
        members = assign_labels((TreeNode(session_id=source.session_id),))
    acc = _Accumulator(policy, identity)

    title, title_residual = acc.redact(source.title)
    acc.residual_masked += title_residual

    blocks = _session_blocks(source.messages, policy, acc)

    # THE SESSION-ID PASS, last and over the frozen document — see the module docstring on why
    # it cannot run earlier. It covers every string the payload carries: the title, each block,
    # the payload's own session id (rendered into the document header, and the source of the
    # download FILENAME), and the report's notes. The notes are in scope because
    # ``blocks_dropped`` is keyed by a block's own ``type`` field, which is persisted material —
    # a transcript whose block type IS a session id would otherwise ship it in the footer.
    ids = _Pseudonymiser(_member_map(members), confirm_ids or _no_oracle, aliases)
    scanned = [
        title,
        *(b.text for b in blocks),
        # Tool ARGUMENTS are in scope for exactly the reason this pass exists: a delegating call
        # carries the child's session id in its own input, so a document that pseudonymised every
        # other string and skipped this one would name in the parameters panel the session it had
        # just replaced everywhere else.
        *(b.tool_args for b in blocks if b.tool_args),
        *acc.blocks_dropped,
    ]
    for text in scanned:
        ids.collect(text)
    ids.resolve()

    title = ids.apply(title)
    blocks = tuple(
        b.model_copy(
            update={
                "text": ids.apply(b.text),
                "tool_args": ids.apply(b.tool_args) if b.tool_args else b.tool_args,
            }
        )
        for b in blocks
    )
    session_label = ids.label_for(source.session_id)
    if ids.applied:
        # Visible to the sharer in the preview dialog before anything leaves, like every other
        # thing this boundary did. Names the handles rather than the ids — printing the mapping
        # would put the raw ids back into the document the note is attached to.
        handles = ", ".join(sorted(set(ids.applied.values())))
        acc.notes.append(f"{len(ids.applied)} session id(s) replaced with public handles ({handles})")
    report = acc.report()
    report = report.model_copy(update={"notes": tuple(ids.apply(note) for note in report.notes)})

    payload = SharePayload(
        # The LABEL, never the real id. ``SharePayload`` is the export document's own model and
        # this field is rendered into its header (``render.py``) and its filename
        # (``share/export.py::_share_filename``), so a raw id here is a raw id on a shared surface.
        session_id=session_label,
        title=title,
        created_at=source.created_at,
        author=policy.owner_display_name,
        blocks=blocks,
        redaction=report,
    )

    # Floor check only: this counts the payload's own bytes, and the renderer (S2) adds the
    # document chrome on top, so the AUTHORITATIVE cap belongs on the rendered document there.
    # Checking here too means an oversized transcript is refused before any rendering work.
    size = _payload_bytes(payload)
    if size > SHARE_HTML_MAX_BYTES:
        raise ShareSnapshotTooLarge(
            f"share payload is {size} bytes, over the {SHARE_HTML_MAX_BYTES}-byte cap; refused rather than truncated"
        )
    return payload


def safe_persona(
    raw: object,
    policy: RedactionPolicy,
    *,
    identity: _Identity | None = None,
    members: Members | None = None,
    confirm_ids: ConfirmIds | None = None,
) -> SharePersona | None:
    """A delegate's persona id → a :class:`SharePersona` that may be rendered, or ``None``.

    THE SECOND ENTRANCE TO THIS BOUNDARY, and it exists because there was a hole where it is.
    ``render.py``'s ``ChildSession.persona`` was filled by the route from
    ``SnapshotPin.members[].persona`` — ``sessions.active_agent_id``, raw — and the document
    ``html.escape``d it and shipped it. A persona carrying an org name, ``/Users/victim/private``,
    a real non-member session id and an ``sk-ant-api03`` key put all four into the exported file,
    past a module that documents itself as post-boundary by construction. It was never
    caller-settable over the API, so this was a structural hole rather than a live exfil
    primitive — but persona ids are deployment-authored and
    ``ScigentGateway._effective_persona``'s delegate branch hands back the stored id unchanged, so
    "nobody can set it" is a fact about today's routes rather than about this string.

    THE SAME TWO GATES AS :func:`_safe_tool_name`, plus the one a tool name gets for free:

    1. **Shape.** :data:`_PERSONA_RE` and :data:`_PERSONA_MAX` — a SCIGENT identifier and nothing
       else. This is what refuses a path, a sentence, or a server-qualified
       ``acme_oncology.internal:merger_dd``: dots and colons are the punctuation of a name that
       belongs to somebody's org rather than to this system, which is the call ``_safe_tool_name``
       already makes for the identical reason.
    2. **Content.** The secret/identity/path passes must change NOTHING. A name is only carried if
       it contained no secret, no identity-denylist literal, no owner email and no absolute path —
       the registry that produced it is not a provenance this boundary can assert.
    3. **Session ids.** A tool name reaches the document as ``ShareBlock`` text and is therefore
       swept by the pseudonym pass in :func:`build_share_snapshot`; a persona is not in any block,
       so the pass is run here. A persona that IS a member id, or one an oracle confirms is a real
       session, is REFUSED rather than substituted: a persona that pseudonymises to a session
       handle was not a persona, and rendering ``other-session-1`` where a specialist's role
       belongs would state something false about the tree.

    Refusal is ``None`` and the section simply renders without a persona line — the same shape a
    delegate with no recorded persona already produces. Nothing is folded into the
    :class:`RedactionReport`: no masked span reaches the document, so counting one would be the
    over-count :meth:`_Accumulator.scratch` exists to prevent.

    ``members``/``confirm_ids`` default to "no tree, no oracle", which still substitutes nothing
    and therefore still refuses nothing on the id gate — see :func:`_no_oracle` for what an absent
    oracle costs. Production passes the pin's members and ``StateDB.existing_session_ids``, exactly
    as :func:`build_share_snapshot` does.
    """
    if not isinstance(raw, str):
        return None
    name = raw.strip()
    if not name or not _PERSONA_RE.fullmatch(name) or len(name) > _PERSONA_MAX:
        return None
    if identity is None:
        identity = _identity_from_env()
    result = _Accumulator(policy, identity).scratch(name)
    if result.text != name or result.residual_paths or result.redaction_error:
        return None
    # A PRIVATE alias map, never the document's: this pass is a test of the string, and a persona
    # that turned out to be a real session should not leave an ``other-session-N`` handle behind in
    # the numbering of a document it is about to be absent from.
    ids = _Pseudonymiser(_member_map(members if members is not None else ()), confirm_ids or _no_oracle)
    ids.collect(name)
    ids.resolve()
    if ids.apply(name) != name:
        return None
    return SharePersona(value=name)


def merge_redaction_reports(reports: Sequence[tuple[str | None, RedactionReport]]) -> RedactionReport:
    """Fold one report per session into the ONE report a document shows. ``(label, report)`` pairs.

    A tree export is many snapshots and one file, and the footer and the preview dialog show a
    single accounting. A report that counted only the host's drops while the document carried four
    sessions would be a lie to the person deciding whether to send the file — and it would be the
    reassuring direction of lie, which is the one worth engineering against.

    Counters SUM and drop reasons sum per key — including ``thinking_included``, which is the one
    counting what the document HAS: a tree's reasoning is the host's plus every delegate's, and a
    line declaring only the host's would understate the document in exactly the direction that
    gets a file sent.

    Notes are prefixed with the member's label
    (``specialist-1: 2 block(s) dropped (image=2)``), because the same sentence about four sessions
    is four different facts and a bare list of them reads as a repeated one. ``None`` as a label
    means the host, whose notes stay unprefixed — it is the document's subject, not one of its
    parts.

    Order is the caller's and is preserved, so the notes read host-first, in tree order.
    """
    secrets = identity = paths = withheld = spans = thinking = 0
    dropped: dict[str, int] = {}
    notes: list[str] = []
    for label, report in reports:
        secrets += report.secrets_masked
        identity += report.identity_masked
        paths += report.paths_rewritten
        withheld += report.blocks_withheld
        spans += report.spans_masked_in_place
        thinking += report.thinking_included
        for key, count in report.blocks_dropped.items():
            dropped[key] = dropped.get(key, 0) + count
        notes.extend(note if label is None else f"{label}: {note}" for note in report.notes)
    return RedactionReport(
        secrets_masked=secrets,
        identity_masked=identity,
        paths_rewritten=paths,
        blocks_dropped=dropped,
        blocks_withheld=withheld,
        spans_masked_in_place=spans,
        thinking_included=thinking,
        notes=tuple(notes),
    )


def redact_ledger_snapshot(
    snapshot: LedgerShareSnapshot,
    policy: RedactionPolicy,
    *,
    confirm_ids: ConfirmIds | None = None,
    aliases: MutableMapping[str, str] | None = None,
    identity: _Identity | None = None,
    members: Members | None = None,
) -> tuple[RedactedLedger, RedactionReport]:
    """Take a ledger snapshot through the SAME passes a transcript takes. Export path only.

    The snapshot (``scigent.state.session_ledger.ledger_share_snapshot``) is built unredacted by
    design; its ``title`` and ``detail`` are model- and
    tool-authored prose — a tool result's first line, a delegation's summary, a workspace relpath —
    so reusing them on the export path would walk them straight around the boundary. Each string
    goes through the secret, identity and path passes (``redact_text``), a residual absolute path is
    masked IN PLACE (counted in ``spans_masked_in_place``), and the session-id pseudonym pass runs
    last over the whole ledger with the document's shared ``aliases``, so a delegate's id inside a
    file node's path reads as its public handle, as it does in the transcript.

    A node is never dropped — structure (ids, parents, fold groups, seq, anchors) is not sharer
    prose and is carried as-is; node ids are opaque ledger handles, not session ids. The snapshot's
    own ``session_id`` is not carried at all: the document already names its subject.

    Returns the ledger the document renders and the report of what it cost; the caller folds the
    report into the document's with :func:`merge_redaction_reports`.
    """
    if identity is None:
        identity = _identity_from_env()
    if members is None:
        members = ()
    acc = _Accumulator(policy, identity)
    ids = _Pseudonymiser(_member_map(members), confirm_ids or _no_oracle, aliases)

    redacted: list[tuple[str, str]] = []
    for node in snapshot.nodes:
        title, title_residual = acc.redact(node.title)
        detail, detail_residual = acc.redact(node.detail)
        acc.residual_masked += title_residual + detail_residual
        ids.collect(title)
        ids.collect(detail)
        redacted.append((title, detail))
    ids.resolve()

    nodes = tuple(
        RedactedLedgerNode(
            node_id=node.node_id,
            parent_id=node.parent_id,
            folded_into=node.folded_into,
            kind=str(node.kind),
            status=str(node.status),
            superseded_by=node.superseded_by,
            title=ids.apply(title),
            detail=ids.apply(detail),
            anchor_message_id=node.anchor_message_id,
            seq=node.seq,
            verdict=node.verdict,
        )
        for node, (title, detail) in zip(snapshot.nodes, redacted, strict=True)
    )
    if ids.applied:
        handles = ", ".join(sorted(set(ids.applied.values())))
        acc.notes.append(f"{len(ids.applied)} session id(s) replaced with public handles in the ledger ({handles})")
    report = acc.report()
    report = report.model_copy(update={"notes": tuple(ids.apply(note) for note in report.notes)})
    return (
        RedactedLedger(revision=snapshot.revision, total=snapshot.total, truncated=snapshot.truncated, nodes=nodes),
        report,
    )


__all__ = [
    "ShareSnapshotTooLarge",
    "build_share_snapshot",
    "merge_redaction_reports",
    "redact_ledger_snapshot",
    "safe_persona",
]
