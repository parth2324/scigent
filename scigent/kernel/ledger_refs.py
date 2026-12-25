"""``@ledger:<node_id>`` references in a user message → a bounded context block for that turn.

The user (Qt "Ask about this", or typing the token) points the agent at one or more nodes of the
composing session's ledger. :func:`render_ledger_refs` resolves those tokens into ONE text block:
each referenced node plus its subtree, with detail, rendered by the single ledger renderer
(:func:`scigent.state.session_ledger.render_ledger`) — this module authors no ledger formatting of
its own beyond the two one-line placeholders below. A reference to a fold ``group`` node therefore
lists the group's folded members in seq order (LEDGER_ONLY.md 4.6); any other group inside a
referenced subtree stays collapsed.

The caller (the agent's turn head, human-origin turns only) adds the block as a hidden PREFIX of the
user content (``content_offset`` covers it), so it persists with the turn, survives compaction and
reaches both backends, while the chat bubble shows only what the user typed.

Never raises: a reference is a convenience, and a failed lookup must not cost the user their turn.

Scope notes (SESSION_LEDGER.md section 7):
* Only the composing session's own ledger is read; cross-session references are unsupported by
  design.
* A fork copies its source's node ids, so a token copied from the SOURCE window resolves against the
  fork's copy of that node (which may since have diverged) -- ids are shared along a fork lineage.
* Tokens resolve only on human-origin turns; an ``@ledger:`` token a parent writes into a delegate's
  task text is passed through verbatim and never resolved against the child's ledger.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from scigent.state.session_ledger import (
    LEDGER_REF_TOKEN_RE,
    MAX_LEDGER_NODES_PER_SESSION,
    MAX_LEDGER_RENDER_CHARS,
    SessionLedgerView,
    render_ledger,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from scigent.state.db import StateDB

__all__ = ["DEFAULT_REF_CHAR_BUDGET", "MAX_LEDGER_REFS", "find_ledger_refs", "render_ledger_refs"]

#: At most this many distinct nodes are resolved per message; later tokens are ignored.
MAX_LEDGER_REFS = 5
#: Default total budget of the rendered block (all references together).
DEFAULT_REF_CHAR_BUDGET = 4000

_log = logging.getLogger(__name__)

# Model-facing placeholders: this is their ONE authored home.
_NOT_FOUND = "[ledger node {node_id} not found]"
_UNAVAILABLE = "[ledger node {node_id} unavailable]"
_TOO_LARGE = "[ledger node {node_id} omitted: over budget]"


def find_ledger_refs(text: str) -> list[str]:
    """The distinct ``@ledger:<id>`` node ids in ``text``, in first-seen order, at most 5."""
    seen: list[str] = []
    for match in LEDGER_REF_TOKEN_RE.finditer(text or ""):
        node_id = match.group(1)
        if node_id not in seen:
            seen.append(node_id)
            if len(seen) >= MAX_LEDGER_REFS:
                break
    return seen


def render_ledger_refs(
    state_db: StateDB,
    session_id: str,
    text: str,
    *,
    char_budget: int = DEFAULT_REF_CHAR_BUDGET,
) -> str | None:
    """Resolve ``text``'s ``@ledger:<id>`` tokens against ``session_id``'s ledger.

    Returns None when ``text`` holds no token. Otherwise one block, never longer than
    ``min(char_budget, MAX_LEDGER_RENDER_CHARS)``, in which each referenced node (deduped, at most
    :data:`MAX_LEDGER_REFS`) is rendered with its subtree and details; the budget is split evenly
    across the references so one large subtree cannot crowd out the others. An id that names no
    node of this session renders ``[ledger node <id> not found]``; if the ledger cannot be read at
    all, each renders ``[ledger node <id> unavailable]``.
    """
    node_ids = find_ledger_refs(text)
    if not node_ids:
        return None
    budget = max(0, min(int(char_budget), MAX_LEDGER_RENDER_CHARS))
    separators = len(node_ids) - 1
    per_ref = max(0, (budget - separators) // len(node_ids))

    view: SessionLedgerView | None
    try:
        view = state_db.get_ledger_view(session_id, limit=MAX_LEDGER_NODES_PER_SESSION)
    except KeyError:  # unknown session: nothing it references can exist
        view = SessionLedgerView(session_id=session_id)
    except Exception:  # noqa: BLE001 - a reference never costs the user their turn
        _log.warning("ledger refs: could not read the ledger of %s", session_id, exc_info=True)
        view = None

    known = {n.node_id for n in view.nodes} if view is not None else set()
    blocks: list[str] = []
    for node_id in node_ids:
        if view is None:
            block = _UNAVAILABLE.format(node_id=node_id)
        elif node_id not in known:
            block = _NOT_FOUND.format(node_id=node_id)
        else:
            try:
                block = render_ledger(view, char_budget=per_ref, root_node_id=node_id, with_detail=True)
            except Exception:  # noqa: BLE001
                _log.warning("ledger refs: could not render node %s of %s", node_id, session_id, exc_info=True)
                block = _UNAVAILABLE.format(node_id=node_id)
        if not block or len(block) > per_ref:
            # Whole-block omission, never a raw slice (which could cut through </ledger-ref>).
            # render_ledger returns '' when the envelope alone does not fit.
            block = _TOO_LARGE.format(node_id=node_id) if node_id in known else block
            if len(block) > per_ref:
                block = ""
        blocks.append(block)
    out = "\n".join(b for b in blocks if b)
    while len(out) > budget and blocks:
        blocks.pop()
        out = "\n".join(b for b in blocks if b)
    return out
