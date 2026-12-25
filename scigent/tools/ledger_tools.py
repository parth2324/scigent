"""The ``ledger`` agent tool: read and write THIS session's ledger (scigent/state/SESSION_LEDGER.md s2).

Every session has exactly one ledger (``scigent.state.session_ledger``); it survives compaction
because the kernel re-injects its rendering after every compaction and load. This module is the
model's explicit write path. It describes WHAT each operation does; WHEN to record is growth policy,
which is deliberately deferred (SESSION_LEDGER.md section 7) and authored nowhere here. Fold groups
(LEDGER_ONLY.md 4.6) are read through ``get`` (members in seq order) and retitled through ``update``
(which pins the title); ``add``/``supersede`` never create one.

Session scoping comes from ``get_active_session_id()`` (fail closed on ``""``), so the tool is safe
for delegate children: each child reads and writes its own ledger. Results are never cacheable
(``_FORCED_VOLATILE_IMPLS``): the cache key carries no session.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import ValidationError

from scigent.bio_tools.wrap import bio_tool
from scigent.kernel.session_context import get_active_session_id
from scigent.state.db import get_state_db
from scigent.state.session_ledger import (
    AUTHORED_LEDGER_NODE_KINDS,
    LEDGER_NODE_ID_RE,
    LedgerAnchor,
    LedgerError,
    LedgerNode,
    LedgerNodeCreate,
    fold_members,
    render_ledger,
)

#: Rendered-output budget for ``view`` / ``get`` (SESSION_LEDGER.md s2).
TOOL_RENDER_BUDGET_CHARS = 6000

LedgerOp = Literal["view", "get", "add", "update", "resolve", "supersede"]
_OPS: tuple[str, ...] = ("view", "get", "add", "update", "resolve", "supersede")


def _ok(**payload: Any) -> dict[str, Any]:
    return {"ok": True, **payload}


def _refuse(code: str, hint: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": code, "hint": hint, **extra}


def _node_payload(node: LedgerNode) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "node_id": node.node_id,
        "parent_id": node.parent_id,
        "kind": node.kind,
        "status": node.status,
        "title": node.title,
    }
    if node.folded_into is not None:
        payload["folded_into"] = node.folded_into
    if node.kind == "group":
        payload["title_pinned"] = node.title_pinned
    return payload


def _invalid_kind() -> dict[str, Any]:
    return _refuse(
        "invalid_kind",
        f"kind must be one of {', '.join(AUTHORED_LEDGER_NODE_KINDS)} (group nodes are created only by folding)",
    )


def _anchor(db: Any, session_id: str) -> LedgerAnchor:
    """The current turn's anchor (compaction-anchors' ContextVar), else the latest user message."""
    try:
        from scigent.kernel.session_context import get_active_ledger_anchor
    except ImportError:  # pragma: no cover - the anchor seam ships with the session ledger
        get_active_ledger_anchor = None  # type: ignore[assignment]
    anchor = get_active_ledger_anchor() if get_active_ledger_anchor is not None else None
    if anchor is not None and anchor.session_id == session_id:
        return anchor
    return db.latest_ledger_anchor(session_id)


def _source_ref(anchor: LedgerAnchor, *, suffix: str = "") -> str | None:
    """``turn:<turn_id>/call:<tool_call_id>`` (the idempotency key: a retried call returns the node it
    already wrote) when the agent bound the executing call's transcript id; NULL otherwise. ``suffix``
    distinguishes a second node one call writes (supersede's replacement)."""
    from scigent.kernel.session_context import get_active_tool_call_id

    call_id = get_active_tool_call_id()
    if not call_id:
        return None
    ref = f"turn:{anchor.turn_id if anchor.turn_id is not None else '-'}/call:{call_id}{suffix}"
    return ref[:256]


def _need(op: str, **values: Any) -> dict[str, Any] | None:
    missing = [
        name for name, value in values.items() if value is None or (isinstance(value, str) and not value.strip())
    ]
    if missing:
        return _refuse("missing_argument", f"op={op} requires {', '.join(missing)}", missing=missing)
    return None


def _bad_node_id(node_id: str) -> dict[str, Any] | None:
    if not LEDGER_NODE_ID_RE.fullmatch(node_id):
        return _refuse("invalid_node_id", "node_id is the 10-hex id shown in [kind <node_id>]; use op=view to list ids")
    return None


def _store_refusal(exc: LedgerError) -> dict[str, Any]:
    return _refuse(exc.code, str(exc))


@bio_tool()
def ledger(
    op: LedgerOp | None = None,
    node_id: str | None = None,
    kind: str | None = None,
    title: str | None = None,
    detail: str | None = None,
    parent_id: str | None = None,
    **_unexpected: Any,
) -> dict[str, Any]:
    """Read or write this session's ledger."""
    if _unexpected:
        return _refuse(
            "unexpected_argument",
            f"ledger does not accept {', '.join(sorted(_unexpected))}",
            unexpected=sorted(_unexpected),
        )
    if op not in _OPS:
        return _refuse("invalid_op", f"op must be one of {', '.join(_OPS)}")
    session_id = get_active_session_id()
    if not session_id:
        return _refuse("no_active_session", "the ledger tool runs only inside a session turn")
    db = get_state_db()
    try:
        if op == "view":
            view = db.get_ledger_view(session_id)
            rendered = render_ledger(view, char_budget=TOOL_RENDER_BUDGET_CHARS)
            return _ok(revision=view.revision, total=view.total, active_total=view.active_total, ledger=rendered)

        if op == "get":
            refusal = _need(op, node_id=node_id) or _bad_node_id(str(node_id))
            if refusal:
                return refusal
            view = db.get_ledger_view(session_id, limit=5000)
            rendered = render_ledger(view, char_budget=TOOL_RENDER_BUDGET_CHARS, root_node_id=node_id, with_detail=True)
            if not rendered:
                return _refuse("unknown_node", f"node {node_id} is not in this session's ledger")
            target = next((n for n in view.nodes if n.node_id == node_id), None)
            if target is not None and target.kind == "group":
                # A fold group: its rendering lists the members in seq order; ids for follow-up gets.
                members = [m.node_id for m in fold_members(view, str(node_id))]
                return _ok(revision=view.revision, node=rendered, members=members)
            return _ok(revision=view.revision, node=rendered)

        if op == "add":
            refusal = _need(op, kind=kind, title=title)
            if refusal:
                return refusal
            if kind not in AUTHORED_LEDGER_NODE_KINDS:
                return _invalid_kind()
            if parent_id is not None and (refusal := _bad_node_id(parent_id)):
                return refusal
            anchor = _anchor(db, session_id)
            try:
                req = LedgerNodeCreate(
                    kind=kind,  # type: ignore[arg-type]
                    title=" ".join(str(title).split()),
                    detail=detail or "",
                    parent_id=parent_id,
                    source_kind="turn",
                    source_ref=_source_ref(anchor),
                    anchor_turn_id=anchor.turn_id,
                    anchor_message_id=anchor.message_id,
                    anchor_message_uuid=anchor.message_uuid,
                )
            except ValidationError as exc:
                return _refuse("invalid_request", f"ledger node is invalid: {exc.errors()[0]['msg']}")
            node = db.add_ledger_node(session_id, req)
            return _ok(node_id=node.node_id, node=_node_payload(node))

        if op == "update":
            refusal = _need(op, node_id=node_id) or _bad_node_id(str(node_id))
            if refusal:
                return refusal
            if title is None and detail is None:
                return _refuse("missing_argument", "op=update requires title and/or detail", missing=["title"])
            # On a fold group a new title is pinned by the store (fold passes stop retitling it).
            node = db.update_ledger_node(session_id, str(node_id), title=title, detail=detail)
            return _ok(node=_node_payload(node))

        if op == "resolve":
            refusal = _need(op, node_id=node_id) or _bad_node_id(str(node_id))
            if refusal:
                return refusal
            node = db.update_ledger_node(session_id, str(node_id), status="resolved")
            return _ok(node=_node_payload(node))

        # supersede
        refusal = _need(op, node_id=node_id, title=title) or _bad_node_id(str(node_id))
        if refusal:
            return refusal
        current = db.get_ledger_node(session_id, str(node_id))
        if current is None:
            return _refuse("unknown_node", f"node {node_id} is not in this session's ledger")
        new_kind = kind or current.kind
        if current.kind == "group":
            return _refuse("invalid_request", "a fold group cannot be superseded; retitle it with op=update")
        if new_kind not in AUTHORED_LEDGER_NODE_KINDS:
            return _invalid_kind()
        anchor = _anchor(db, session_id)
        try:
            replacement = LedgerNodeCreate(
                kind=new_kind,  # type: ignore[arg-type]
                title=" ".join(str(title).split()),
                detail=detail or "",
                source_kind="turn",
                source_ref=_source_ref(anchor),
                anchor_turn_id=anchor.turn_id,
                anchor_message_id=anchor.message_id,
                anchor_message_uuid=anchor.message_uuid,
            )
        except ValidationError as exc:
            return _refuse("invalid_request", f"ledger node is invalid: {exc.errors()[0]['msg']}")
        if current.status == "superseded" and current.superseded_by and replacement.source_ref is not None:
            # A retried call (same transcript call id) already superseded this node: return its result.
            prior = db.get_ledger_node(session_id, current.superseded_by)
            if prior is not None and prior.source_ref == replacement.source_ref:
                return _ok(node_id=prior.node_id, superseded=str(node_id), node=_node_payload(prior))
        node = db.supersede_ledger_node(session_id, str(node_id), replacement)
        return _ok(node_id=node.node_id, superseded=str(node_id), node=_node_payload(node))
    except LedgerError as exc:
        return _store_refusal(exc)
    except KeyError:
        return _refuse("no_active_session", "this session has no row in the state store")
