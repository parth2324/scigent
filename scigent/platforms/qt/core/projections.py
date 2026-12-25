"""Session-ledger read models -> Qt ``contracts`` (``Ledger`` / ``LedgerNode``). Pure.

The ledger graph draws plain nodes; these functions are that presentation projection for the
desktop: they read the validated StateDB models (``SessionLedgerView`` /
``state.session_ledger.LedgerNode``) and decide nothing about the ledger itself. Inputs are
duck-typed (pydantic models or plain mappings), so the tests drive them with simple fakes.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from scigent.platforms.qt.contracts import LEDGER_FORK_BLOCK_DELEGATE, Ledger, LedgerNode
from scigent.platforms.qt.core.wire import epoch_of
from scigent.state import session_ledger  # pure pydantic, no Qt: the verdict rules' one home

logger = logging.getLogger(__name__)


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


# --------------------------------------------------------------------------------------------------
# Ledger
# --------------------------------------------------------------------------------------------------


def _opt_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def ledger_node_from_model(
    node: Any, *, session_id: str, verdict: str | None = None, verdict_reason: str = ""
) -> LedgerNode:
    """``state.session_ledger.LedgerNode`` (or a mapping of the same shape) -> ``contracts.LedgerNode``.

    The anchor is flattened; its ``session_id`` wins over the caller's when present (a fork copies
    nodes whose anchors keep pointing at their SOURCE turn — see SESSION_LEDGER.md open question 4).
    ``verdict`` / ``verdict_reason`` are derived over the whole view (:func:`ledger_verdicts`).
    """
    anchor = _get(node, "anchor")
    return LedgerNode(
        node_id=str(_get(node, "node_id")),
        parent_id=_get(node, "parent_id"),
        kind=str(_get(node, "kind") or "note"),
        status=str(_get(node, "status") or "active"),
        title=str(_get(node, "title") or ""),
        detail=str(_get(node, "detail") or ""),
        source_kind=str(_get(node, "source_kind") or "turn"),
        source_ref=_get(node, "source_ref"),
        session_id=str(_get(anchor, "session_id") or session_id),
        turn_id=_opt_int(_get(anchor, "turn_id")),
        message_id=_opt_int(_get(anchor, "message_id")),
        message_uuid=_get(anchor, "message_uuid") or None,
        created_at=epoch_of(_get(node, "created_at")),
        updated_at=epoch_of(_get(node, "updated_at")),
        superseded_by=_get(node, "superseded_by"),
        folded_into=_get(node, "folded_into") or None,
        title_pinned=bool(_get(node, "title_pinned", False)),
        verdict=verdict,
        verdict_reason=verdict_reason,
    )


def ledger_verdicts(raw: Sequence[Any]) -> dict[str, tuple[str, str]]:
    """``node_id -> (verdict, reason)`` for the verdict-bearing nodes of a view's ``raw`` state nodes.

    The rules are ``state.session_ledger``'s (``latest_verdicts`` / ``criterion_verdict`` /
    ``unit_tally`` / ``aggregate_verdict``): a ``criterion`` gets its newest verdict and that verdict
    node's detail as the reason; a ``unit`` / ``contract`` gets its unit's aggregate. Other kinds are
    absent (``None`` downstream). A helper failure (a malformed view) leaves every verdict unset.
    """
    if not any(_get(n, "kind") in ("criterion", "contract", "unit") for n in raw):
        return {}
    try:
        latest = session_ledger.latest_verdicts(raw)
        out: dict[str, tuple[str, str]] = {}
        for n in raw:
            kind, node_id = _get(n, "kind"), str(_get(n, "node_id"))
            if kind == "criterion":
                reason = str(_get(latest.get(node_id), "detail") or "")
                out[node_id] = (session_ledger.criterion_verdict(node_id, latest), reason)
            elif kind in ("contract", "unit"):
                out[node_id] = (session_ledger.aggregate_verdict(session_ledger.unit_tally(raw, node_id)), "")
        return out
    except Exception:  # noqa: BLE001 - a projection never fails the ledger read
        logger.debug("ledger verdict projection failed", exc_info=True)
        return {}


def _verdict_kwargs(entry: tuple[str, str] | None) -> dict[str, Any]:
    return {} if entry is None else {"verdict": entry[0], "verdict_reason": entry[1]}


def ledger_from_view(
    session_id: str,
    view: Any,
    *,
    forkable: bool = True,
    fork_block_reason: str | None = None,
) -> Ledger:
    """``StateDB.get_ledger_view`` (``SessionLedgerView``) -> ``Ledger`` (nodes in seq order).

    Fold groups, closed units and their members are projected as they are stored; ``Ledger.top_level``
    / ``Ledger.members`` derive the folded top level (``state.session_ledger.top_level_nodes`` /
    ``fold_members``). Criterion / contract / unit nodes carry their verdict (:func:`ledger_verdicts`).
    """
    raw = list(_get(view, "nodes", ()) or ())
    if all(isinstance(_get(n, "seq"), int) for n in raw):
        raw.sort(key=lambda n: _get(n, "seq"))
    verdicts = ledger_verdicts(raw)
    nodes = tuple(
        ledger_node_from_model(n, session_id=session_id, **_verdict_kwargs(verdicts.get(str(_get(n, "node_id")))))
        for n in raw
    )
    return Ledger(
        session_id=session_id,
        revision=int(_get(view, "revision", 0) or 0),
        nodes=nodes,
        total=int(_get(view, "total", 0) or len(nodes)),
        active_total=int(_get(view, "active_total", 0) or 0),
        truncated=bool(_get(view, "truncated", False)),
        forkable=forkable,
        fork_block_reason=None if forkable else (fork_block_reason or LEDGER_FORK_BLOCK_DELEGATE),
    )
