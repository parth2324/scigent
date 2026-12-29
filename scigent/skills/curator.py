"""Skill curator report: flags agent-authored skills that fail often.

``run_curator_pass`` runs from the post-turn trigger on the schedule in ``curator_schedule``. It
writes ``REPORT.md`` and ``run.json`` under the project's ``.curator_runs/`` folder and changes
no skill. A "failure" is a gated turn that loaded the skill and went red.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from scigent import resolve_ids
from scigent.config import ScigentConfig
from scigent.state.db import get_state_db

logger = logging.getLogger(__name__)

# A skill is flagged when its lifetime failure rate exceeds the threshold over a meaningful
# sample; the floor kills the "1-of-2 fluke = 50%" case.
MIN_LOADS_FOR_FLAG = 5
FAILURE_RATE_THRESHOLD = 0.30


def failure_rate(row: dict) -> float:
    """Lifetime failure rate for a skill_usage row: failure_count / load_count.

    Guards load_count==0 (returns 0.0). A "failure" is a gated turn that loaded the
    skill and went red (reviewer red OR soul_check red).
    """
    loads = row.get("load_count") or 0
    return (row.get("failure_count") or 0) / loads if loads else 0.0


def flagged_skills(
    *,
    user_id: str = "local",
    project_id: str = "default",
    min_loads: int = MIN_LOADS_FOR_FLAG,
    threshold: float = FAILURE_RATE_THRESHOLD,
) -> list[dict]:
    """Agent-authored skills whose lifetime failure_rate exceeds ``threshold`` over a
    meaningful sample (``load_count >= min_loads``). Read-only.
    """
    db = get_state_db()
    user_id_int, project_id_int = resolve_ids(user_id, project_id)
    rows = db.list_skill_usage(user_id_int=user_id_int, project_id_int=project_id_int, created_by="agent")
    return [r for r in rows if (r.get("load_count") or 0) >= min_loads and failure_rate(r) > threshold]


def build_curator_report(*, flagged: list[dict], project_id: str = "default") -> dict:
    """Build the curator report: the advisory failure-rate flags for ``project_id``."""
    lines: list[str] = [
        "# Skill curator report",
        "",
        f"- Project: `{project_id}`",
        "",
        "## Flagged skills (advisory)",
        "_Lifetime failure rate over a minimum-load floor. Surfaced for human attention only._",
    ]
    if flagged:
        for f in flagged:
            loads = f.get("load_count") or 0
            fails = f.get("failure_count") or 0
            rate = (fails / loads) if loads else 0.0
            lines.append(
                f"- `{f.get('root', '?')}/{f.get('name', '?')}` — "
                f"{fails}/{loads} loads failed (lifetime rate {rate:.0%})"
            )
    else:
        lines.append("- (none)")
    return {"markdown": "\n".join(lines), "counts": {"flagged": len(flagged)}, "flagged": flagged}


def _write_run_artifacts(config: ScigentConfig, user_id: str, project_id: str, report: dict, now: datetime) -> str:
    """Persist REPORT.md + run.json under project_dir(user_id, project_id)/.curator_runs/<utc-id>/."""
    run_id = now.strftime("%Y-%m-%dT%H-%M-%SZ")
    out = config.project_dir(user_id, project_id) / ".curator_runs" / run_id
    out.mkdir(parents=True, exist_ok=True)
    (out / "REPORT.md").write_text(report.get("markdown", ""), encoding="utf-8")
    payload = {k: v for k, v in report.items() if k != "markdown"}
    (out / "run.json").write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return str(out)


def run_curator_pass(
    *,
    config: ScigentConfig | None = None,
    user_id: str = "local",
    project_id: str = "default",
    now: datetime | None = None,
) -> dict:
    """Bump the schedule clock and write the report; return ``{ok, report, report_path}``."""
    config = config or ScigentConfig.from_env()
    now = now or datetime.now(timezone.utc)
    from scigent.skills import curator_schedule  # local: keep schedule optional + avoid cycles

    try:
        curator_schedule.mark_run_started(config=config, user_id=user_id, project_id=project_id, now=now)
    except Exception:  # noqa: BLE001
        logger.debug("curator schedule bump failed", exc_info=True)

    flagged = flagged_skills(user_id=user_id, project_id=project_id)
    report = build_curator_report(flagged=flagged, project_id=project_id)
    report_path = _write_run_artifacts(config, user_id, project_id, report, now)
    return {"ok": True, "report": report, "report_path": report_path}
