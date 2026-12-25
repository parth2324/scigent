"""Campaign API — programmatic entry + tool surface.

``launch_campaign(hypothesis, iterations)`` runs N sequential child Minds, each
exploring a focused sub-question derived from the hypothesis and the previous
iteration's findings. Cheap, deterministic, and a stepping-stone to full MCTS.

State is persisted in ``campaigns`` + ``campaign_iterations`` so:
- ``scigent campaign list`` shows recent runs
- ``scigent campaign status <id>`` shows iteration-by-iteration progress
- Crash recovery is simple: any campaign still in 'running' on restart can be
  re-launched manually with the remaining iterations.

``campaigns`` also carries a ``(user_id, project_id)`` partition, stamped below from the LAUNCHING
session's active profile. It records the project where the campaign was authored/run and stays in
that project when its launching session moves: ``StateDB.move_session_to_project`` deliberately
does not rewrite campaign rows. The only later partition writer is ``StateDB.delete_project``,
which reparents the campaign onto ``default`` because the source project no longer exists
(SOFT-3155). Attribution back to the launcher remains the catalogue edge
``campaign_iterations.child_session_id -> sessions.parent_session_id``; it is provenance, not a
reason to derive campaign ownership from the launcher's current project.
"""

from __future__ import annotations

import math
import uuid
from typing import Any

from pydantic import BaseModel, Field

from scigent.bio_tools.wrap import bio_tool
from scigent.config import ScigentConfig
from scigent.profile import get_profile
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


def _required_child_cost_usd(state_db: Any, result: dict[str, Any]) -> float:
    child_session_id = result.get("child_session_id")
    if not isinstance(child_session_id, str) or not child_session_id:
        raise ValueError("missing child_session_id")
    cost = state_db.session_cost_usd_if_recorded(child_session_id)
    if cost is None:
        raise ValueError("missing child cost ledger row")
    if not math.isfinite(cost) or cost < 0:
        raise ValueError("invalid child cost ledger total")
    return cost


@bio_tool()
def launch_campaign(
    hypothesis: str,
    iterations: int = 3,
    tool_allowlist: str = "",
    cost_cap_usd: float = 5.0,
    max_iter_per_child: int = 12,
) -> dict[str, Any]:
    """Launch + run + return summary in one synchronous call.

    Parameters
    ----------
    hypothesis
        The research question driving the campaign.
    iterations
        How many child Minds to spawn. Capped at 10 for safety.
    tool_allowlist
        Comma-separated tool names each child can use. Empty = inherit parent.
    cost_cap_usd
        Halt the campaign if cumulative cost exceeds this. Default $5.
    max_iter_per_child
        Iteration budget per child Mind.
    """
    iterations = max(1, min(int(iterations), 10))
    config = ScigentConfig.from_env()
    state_db = get_state_db(config)

    from scigent.delegation.spawn import (  # late import — avoids circular
        _resolve_parent_context,
        delegate_task,
    )

    parent_ctx = _resolve_parent_context()
    if not parent_ctx:
        return {
            "ok": False,
            "error": "no_parent_context",
            "hint": "launch_campaign must run inside a ScigentAgent conversation.",
        }

    # Honor the caller's partition. get_profile() resolves to the ACTIVE session's profile —
    # the kernel publishes it per tool dispatch (``set_active_profile`` in ``_invoke_tool``), and
    # this runs inside one. Before that seam existed this read the process-global singleton, which
    # in a gateway process is nobody's profile: every campaign was stamped 'local'/'default'
    # regardless of the launching session's project (SOFT-2993 follow-up). The comment here used to
    # claim the gateway "sets a non-default profile" — it never did; it hands each agent its own
    # object. Hardcoding the literals would still be a partition-awareness leak (ADR: build
    # partition-aware now); reading the ambient profile is how that is honored.
    profile = get_profile()
    campaign_id = str(uuid.uuid4())
    state_db.create_campaign(
        campaign_id=campaign_id,
        user_id_int=profile.user_id_int,
        project_id_int=profile.project_id_int,
        hypothesis=hypothesis,
        max_iterations=iterations,
        config={
            "tool_allowlist": tool_allowlist,
            "cost_cap_usd": cost_cap_usd,
            "max_iter_per_child": max_iter_per_child,
        },
    )

    iteration_summaries: list[dict[str, Any]] = []
    total_cost = 0.0
    final_status = "completed"
    prior_text = "No prior iterations — this is iteration 1."

    for i in range(1, iterations + 1):
        brief = (
            f"Campaign iteration {i}/{iterations} on hypothesis:\n"
            f"  {hypothesis}\n\n"
            f"{prior_text}\n\n"
            f"For THIS iteration: identify one focused sub-question that advances "
            f"the hypothesis given what's already been explored. Run the relevant "
            f"analyses with the available tools. Return a structured summary "
            f"with: sub_question, approach, findings (specific numbers), and "
            f"what to explore next."
        )

        try:
            # background=False (REQUIRED): a campaign runs its children SEQUENTIALLY and reads each child's
            # synchronous text / child_session_id, then reads cost from the authoritative child ledger.
            # delegate_task now defaults omitted → async for the interactive host (SOFT-1514 PR1); the
            # scheduler is a depth-0 Python caller, so it MUST opt out of that default or it would get a
            # fire-and-forget handle instead of the result its loop depends on.
            result = delegate_task(
                task_brief=brief,
                tool_allowlist=tool_allowlist,
                max_iterations=max_iter_per_child,
                background=False,
            )
        except Exception as exc:  # noqa: BLE001
            state_db.record_iteration(
                campaign_id=campaign_id,
                iteration=i,
                brief=brief[:2000],
                child_session_id=None,
                status="failed",
                cost_usd=None,
                summary=f"exception: {exc!r}",
            )
            final_status = "failed"
            break

        if not result.get("ok"):
            # SOFT-2616: this is where a governance-stopped child lands, and that is deliberate rather
            # than incidental. ``delegate_task``'s ``ok`` is derived from the child's exit reason
            # (``terminal_status(...) != "error"``), so a child the kernel STOPPED arrives here instead
            # of falling through to be recorded ``completed`` — which would have shown a green iteration
            # that produced no research AND threaded the stop string forward as this iteration's
            # FINDINGS into the next brief's ``prior_text``. A second, ``terminal_status``-based gate
            # below the fall-through would be dead code (``ok`` is true there by construction), so this
            # is the single gate; ``test_a_campaign_iteration_stopped_by_governance_is_recorded_failed``
            # pins it.
            #
            # This branch was written for PRE-spawn refusals, where there is no child and no spend, so
            # it hardcoded ``child_session_id=None, cost_usd=None``. Routing POST-spawn stops through it
            # made both wrong: ``_delegation_stop`` runs at the loop head of EVERY iteration, so a child
            # can burn paid iterations and then stop, and dropping its cost here also drops it from
            # ``total_cost`` (the accumulate below is never reached), from the returned
            # ``total_cost_usd`` and from ``status_campaign``'s sum — while the child id is the
            # operator's only handle on what stopped. Both are carried through when present; a
            # pre-spawn refusal has neither key and still records ``None``.
            #
            # The summary names the REASON: a stopped child's envelope carries ``exit_reason`` and no
            # ``error`` key, so reading only ``error`` recorded "delegate_task failed: None".
            reason = result.get("error") or result.get("exit_reason") or "unknown"
            failed_cost: float | None = None
            if result.get("child_session_id"):
                try:
                    failed_cost = _required_child_cost_usd(state_db, result)
                except Exception:  # noqa: BLE001 — unavailable accounting cannot reopen a failed path
                    failed_cost = None
            if failed_cost is not None:
                total_cost += failed_cost
            stopped_partial = result.get("partial_result")
            if result.get("status") == "stopped" and isinstance(stopped_partial, dict):
                summary = (
                    f"delegate_task stopped: {reason}; child_session_id={result.get('child_session_id')}; "
                    "call get_delegation_result with that child_session_id before re-delegating"
                )
            else:
                summary = f"delegate_task failed: {reason}"
            state_db.record_iteration(
                campaign_id=campaign_id,
                iteration=i,
                brief=brief[:2000],
                child_session_id=result.get("child_session_id"),
                status="failed",
                cost_usd=failed_cost,
                summary=summary,
            )
            final_status = "failed"
            break

        try:
            child_cost = _required_child_cost_usd(state_db, result)
        except Exception as exc:  # noqa: BLE001 — missing/invalid accounting fails the campaign closed
            state_db.record_iteration(
                campaign_id=campaign_id,
                iteration=i,
                brief=brief[:2000],
                child_session_id=result.get("child_session_id"),
                status="failed",
                cost_usd=None,
                summary=f"delegate_task failed: child cost accounting unavailable ({type(exc).__name__})",
            )
            final_status = "failed"
            break
        total_cost += child_cost
        summary_text = (result.get("text") or "")[:6000]

        state_db.record_iteration(
            campaign_id=campaign_id,
            iteration=i,
            brief=brief[:2000],
            child_session_id=result.get("child_session_id"),
            status="completed",
            cost_usd=child_cost,
            summary=summary_text,
        )
        iteration_summaries.append(
            {
                "iteration": i,
                "summary": summary_text,
                "cost_usd": child_cost,
            }
        )

        if cost_cap_usd > 0 and total_cost >= cost_cap_usd:
            final_status = "cancelled"
            break

        body = summary_text.strip()
        if len(body) > 1500:
            body = body[:750] + " […] " + body[-750:]
        entry = f"  Iteration {i}:\n    {body}"
        prior_text = f"Prior iterations:\n{entry}" if i == 1 else prior_text + f"\n{entry}"

    aggregate_summary = _aggregate_findings(iteration_summaries)
    state_db.finalize_campaign(
        campaign_id=campaign_id,
        status=final_status,
        summary=aggregate_summary,
    )

    return {
        # SOFT-2100: ok reflects real success — a cost-capped (cancelled) or
        # failed campaign is not ok, even though the run completed cleanly.
        "ok": final_status == "completed",
        "campaign_id": campaign_id,
        "status": final_status,
        "iterations_completed": len(iteration_summaries),
        "total_cost_usd": total_cost,
        "iterations": iteration_summaries,
        "aggregate_summary": aggregate_summary,
    }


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


def _aggregate_findings(iters: list[dict[str, Any]]) -> str:
    if not iters:
        return "No iterations completed."
    return "\n\n".join(f"### Iteration {it['iteration']}\n{it['summary']}" for it in iters)
