"""Delegation lineage model + query (h7, SOFT-1514).

Pure: builds an in-memory tree from the state DB by walking ``sessions.parent_session_id``,
joining per-node cost (``cost_ledger``), tool count (``tool_audit``), and the durable outcome
(``status``/``exit_reason``/``ended_at``) stamped by the delegation layer. NO rich/CLI imports —
the ``scigent delegation tree`` admin command renders it (``scigent/cli.py``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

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
