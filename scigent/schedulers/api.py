"""Campaign API — status, listing and cancellation of campaign records.

The ``launch_campaign`` tool (``scigent.tools.campaign``) runs N sequential child Minds, each
exploring a focused sub-question derived from the hypothesis and the previous
iteration's findings. Cheap, deterministic, and a stepping-stone to full MCTS.

State is persisted in ``campaigns`` + ``campaign_iterations`` so:
- ``scigent campaign list`` shows recent runs
- ``scigent campaign status <id>`` shows iteration-by-iteration progress
- Crash recovery is simple: any campaign still in 'running' on restart can be
  re-launched manually with the remaining iterations.

``campaigns`` also carries a ``(user_id, project_id)`` partition, stamped by ``launch_campaign`` from the LAUNCHING
session's active profile. It records the project where the campaign was authored/run and stays in
that project when its launching session moves: ``StateDB.move_session_to_project`` deliberately
does not rewrite campaign rows. The only later partition writer is ``StateDB.delete_project``,
which reparents the campaign onto ``default`` because the source project no longer exists
(SOFT-3155). Attribution back to the launcher remains the catalogue edge
``campaign_iterations.child_session_id -> sessions.parent_session_id``; it is provenance, not a
reason to derive campaign ownership from the launcher's current project.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from scigent.state.db import get_state_db


class Campaign(BaseModel):
    """Snapshot of a campaign's state — returned by status_campaign."""

    id: str
    hypothesis: str
    status: str
    max_iterations: int
    completed_iterations: int
    total_cost_usd: float
    iterations: list[dict[str, Any]] = Field(default_factory=list)
    result_summary: str | None = None


def status_campaign(campaign_id: str) -> Campaign | None:
    state_db = get_state_db()
    row = state_db.get_campaign(campaign_id)
    if not row:
        return None
    iters = state_db.list_campaign_iterations(campaign_id)
    total_cost = sum(float(it.get("cost_usd") or 0.0) for it in iters)
    return Campaign(
        id=row["id"],
        hypothesis=row["hypothesis"],
        status=row["status"],
        max_iterations=int(row["max_iterations"]),
        completed_iterations=sum(1 for it in iters if it.get("status") == "completed"),
        total_cost_usd=total_cost,
        iterations=iters,
        result_summary=row.get("result_summary"),
    )


def list_campaigns(user_id_int: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
    return get_state_db().list_campaigns(user_id_int=user_id_int, limit=limit)


def cancel_campaign(campaign_id: str) -> bool:
    """Mark a campaign cancelled. (Synchronous MVP — no in-flight cascade yet.)"""
    state_db = get_state_db()
    row = state_db.get_campaign(campaign_id)
    if not row:
        return False
    if row["status"] in {"completed", "failed", "cancelled"}:
        return False
    state_db.finalize_campaign(
        campaign_id=campaign_id,
        status="cancelled",
        summary=row.get("result_summary"),
    )
    return True
