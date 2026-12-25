"""Deterministic skill curator (f5, SOFT-1323) — Layer A of the curator.

A pure, no-LLM recency state machine over the f4 ``skill_usage`` table. It ages
agent-authored skills active → stale (30d idle) → archived (90d idle), reactivates
a stale skill that was used again, and never touches pinned, user-owned, or bundled
skills. Archive is a recoverable ``mv`` into ``<root>/.archive/`` (via
``manage.archive_skill``), never a delete. Counts are advisory; recency drives every
transition. The trigger/CLI and the LLM consolidation fork are f7; this is the core.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from scigent import resolve_ids
from scigent.config import ScigentConfig
from scigent.skills import manage
from scigent.skills.index import get_skills_index
from scigent.skills.provenance import (
    AGENT_AUTHORED,
    reset_current_write_origin,
    set_current_write_origin,
)
from scigent.state.db import get_state_db

logger = logging.getLogger(__name__)

DEFAULT_STALE_AFTER_DAYS = 30
DEFAULT_ARCHIVE_AFTER_DAYS = 90

# step 9: a skill is flagged when its lifetime failure_rate exceeds the threshold over a
# meaningful sample. The floor kills the "1-of-2 fluke = 50%" case; flagging is advisory
# (surfaced in f7's dry-run report), never an auto-archive.
MIN_LOADS_FOR_FLAG = 5
FAILURE_RATE_THRESHOLD = 0.30

_ACTIVITY_FIELDS = ("last_used_at", "last_viewed_at", "last_patched_at")

CURATOR_REVIEW_PROMPT = (
    "You are running as SCIGENT's background skill CURATOR. This is an UMBRELLA-BUILDING "
    "consolidation pass, not a passive audit and not a duplicate-finder.\n\n"
    "READ-ONLY PREVIEW MODE — IMPORTANT: this pass runs against a hard dry-run gate. Every "
    "mutating call you make (skill_manage create/patch/delete) is DENIED, but your full "
    "intent — including the bodies you author and the absorbed_into targets you declare — is "
    "RECORDED as a proposal. Denials are EXPECTED and not errors; do NOT retry a denied call "
    "or treat the denial as a failure. A human reviews your proposal and a deterministic "
    "replay applies it later. Make your calls exactly as if you were mutating the tree.\n\n"
    "The goal of the skill collection is a LIBRARY OF CLASS-LEVEL INSTRUCTIONS AND "
    "EXPERIENTIAL KNOWLEDGE. Hundreds of narrow skills, each capturing one session's specific "
    "bug, is a FAILURE of the library — not a feature. An agent searching skills matches on "
    "DESCRIPTIONS, not exact names; one broad umbrella skill with labeled subsections beats "
    "five narrow siblings for discoverability.\n\n"
    "Hard rules — do not violate:\n"
    "1. The candidate list below is already filtered to agent-created skills. Do not propose "
    "touching bundled, pinned, or user-authored skills.\n"
    "2. Never propose destroying a skill. Archiving (skill_manage action='delete') is the "
    "maximum destructive action — it is a recoverable move into the root's .archive/.\n"
    "3. Do NOT use usage counters as a reason to skip consolidation. The counters are new "
    "and often zero. Judge overlap on CONTENT, not on use_count. 'use=0' is absence of "
    "evidence, not evidence a skill is valuable.\n"
    "4. Do NOT reject consolidation because 'each skill has a distinct trigger'. Pairwise "
    "distinctness is the wrong bar. The right bar is: 'would a maintainer write this as N "
    "separate skills, or as one skill with N labeled subsections?' When the answer is the "
    "latter, merge.\n\n"
    "How to work — not optional:\n"
    "1. Scan the full candidate list. Identify PREFIX CLUSTERS (skills sharing a first word "
    "or domain keyword). Expect several clusters.\n"
    "2. For each cluster with 2+ members, ask 'what is the UMBRELLA CLASS these skills all "
    "serve?' If a maintainer would name that class and write one skill for it, pick (or "
    "create) the umbrella and absorb the siblings.\n"
    "3. Two ways to consolidate:\n"
    "   a. MERGE INTO AN EXISTING UMBRELLA — one cluster member is already broad enough. "
    "Call skill_manage action='patch' on it with a body that adds a labeled section for each "
    "sibling's unique insight, then delete the siblings (absorbed_into=<umbrella>).\n"
    "   b. CREATE A NEW UMBRELLA — no member is broad enough. Call skill_manage "
    "action='create' to write a class-level SKILL.md whose body covers the shared workflow "
    "with short labeled subsections, then delete the absorbed narrow siblings "
    "(absorbed_into=<the new umbrella>).\n"
    "4. Iterate. After one consolidation round, scan the remaining set for the next umbrella "
    "opportunity. Don't stop after a couple of merges.\n\n"
    "Your tools:\n"
    "  - load_skill                      — read a skill's current body\n"
    "  - skill_manage action='patch'     — add sections to an existing umbrella body\n"
    "  - skill_manage action='create'    — create a new umbrella SKILL.md\n"
    "  - skill_manage action='delete'    — archive a skill. You MUST pass "
    "absorbed_into='<umbrella>' when you merged its content into another skill, or "
    "absorbed_into='' when you are truly pruning with no forwarding target. This declaration "
    "is the authoritative consolidate-vs-prune signal — it is captured even though the call "
    "is denied in preview mode.\n\n"
    "'keep' is legitimate ONLY when a skill is already a class-level umbrella and no merge "
    "would improve discoverability. 'narrow but distinct' is NOT a reason to keep — it's a "
    "reason to move it under an umbrella as a subsection.\n\n"
    "When done, write a short human summary AND a structured machine-readable block. The "
    "block is for human readability; your absorbed_into declarations on the delete calls are "
    "the authoritative signal. Format EXACTLY:\n\n"
    "## Structured summary (required)\n"
    "```yaml\n"
    "consolidations:\n"
    "  - from: <old-skill-name>\n"
    "    into: <umbrella-skill-name>\n"
    "    reason: <one short sentence — why merged>\n"
    "prunings:\n"
    "  - name: <skill-name>\n"
    "    reason: <one short sentence — why archived with no merge target>\n"
    "```\n"
    "Every skill you proposed to archive MUST appear in exactly one list. Leave a list empty "
    "(`consolidations: []`) if none. Do not omit the block."
)


def _parse(value: str | None) -> datetime | None:
    """Parse an ISO-8601 or space-separated timestamp defensively; tz-naive is treated as UTC."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _latest_activity(row: dict) -> datetime | None:
    """Newest of used/viewed/patched. Creation is NOT activity (donor parity)."""
    stamps = [d for d in (_parse(row.get(f)) for f in _ACTIVITY_FIELDS) if d is not None]
    return max(stamps) if stamps else None


def apply_automatic_transitions(
    *,
    user_id: str = "local",
    project_id: str = "default",
    now: datetime | None = None,
    config: ScigentConfig | None = None,
) -> dict:
    """Age agent-authored skills by recency. Pure decision; effects via f4 + manage.

    Returns ``{"checked", "marked_stale", "archived", "reactivated"}``. Walks only
    ``created_by='agent'`` rows; skips pinned. At most one transition per skill per
    pass, evaluated in archive → stale → reactivate order. Best-effort per skill.
    """
    now = now or datetime.now(timezone.utc)
    stale_cutoff = now - timedelta(days=DEFAULT_STALE_AFTER_DAYS)
    archive_cutoff = now - timedelta(days=DEFAULT_ARCHIVE_AFTER_DAYS)
    db = get_state_db()
    user_id_int, project_id_int = resolve_ids(user_id, project_id)
    counts = {"checked": 0, "marked_stale": 0, "archived": 0, "reactivated": 0}

    for row in db.list_skill_usage(user_id_int=user_id_int, project_id_int=project_id_int, created_by="agent"):
        counts["checked"] += 1
        if row.get("pinned"):
            continue
        # Never-active skills anchor on created_at so a brand-new skill doesn't
        # instantly archive; recency (not use_count) drives every transition.
        anchor = _latest_activity(row) or _parse(row.get("created_at")) or now
        state = row.get("state", "active")
        root = row["root"]
        name = row["name"]
        try:
            if anchor <= archive_cutoff and state != "archived":
                res = manage.archive_skill(name, scope=root, config=config, user_id=user_id, project_id=project_id)
                if res.get("ok"):
                    counts["archived"] += 1
            elif anchor <= stale_cutoff and state == "active":
                db.set_skill_state(
                    user_id_int=user_id_int, project_id_int=project_id_int, root=root, name=name, state="stale"
                )
                counts["marked_stale"] += 1
            elif anchor > stale_cutoff and state == "stale":
                db.set_skill_state(
                    user_id_int=user_id_int, project_id_int=project_id_int, root=root, name=name, state="active"
                )
                counts["reactivated"] += 1
        except Exception:  # best-effort: one bad skill never aborts the pass
            logger.debug("curator transition failed for %s/%s", root, name, exc_info=True)

    return counts


def failure_rate(row: dict) -> float:
    """Lifetime failure rate for a skill_usage row: failure_count / load_count.

    Guards load_count==0 (returns 0.0). A "failure" is a gated turn that loaded the
    skill and went red (reviewer red OR soul_check red) — see the step-9 design note.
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
    meaningful sample (``load_count >= min_loads``). Read-only; the curator FLAGS these
    for human attention in f7's dry-run report — it NEVER auto-archives on failure
    (counts are advisory). The floor stops a tiny-sample fluke from tripping the rate.
    """
    db = get_state_db()
    user_id_int, project_id_int = resolve_ids(user_id, project_id)
    rows = db.list_skill_usage(user_id_int=user_id_int, project_id_int=project_id_int, created_by="agent")
    return [r for r in rows if (r.get("load_count") or 0) >= min_loads and failure_rate(r) > threshold]


def extract_delete_declarations(
    *,
    session_id: str,
    config: ScigentConfig | None = None,
    include_dropped: bool = False,
):
    """Read the curator fork's delete-time ``absorbed_into`` declarations back from the
    audit log (f7, SOFT-1325). The fork's mutating ``skill_manage(action='delete')`` calls
    are DENIED by the dry-run gate, so they never reach the dispatched-call log — but the
    gate audits the full args, so ``StateDB.list_tool_calls`` is the authoritative source.

    Returns ``{skill_name: {"into": "<umbrella>" | "", "declared": True}}``. ``into == ""``
    is an explicit prune. A delete that OMITS the ``absorbed_into`` key (a bare delete) is
    DROPPED — the model didn't declare intent, so the caller treats it as undeclared
    (and the replay rejects bare deletes, decision #10). Ported from Hermes
    ``_extract_absorbed_into_declarations``.

    With ``include_dropped=True`` returns ``(declarations, dropped)`` where ``dropped`` is the
    sorted list of skill names whose delete was dropped for being undeclared (M4) — so the
    report can honestly surface that the model attempted N undeclared deletes. The default
    (``include_dropped=False``) returns only the declarations dict (backward-compatible).
    """
    _ = config  # forward-compat: a future multi-partition get_state_db(config) keys here.
    db = get_state_db()
    out: dict[str, dict] = {}
    dropped: set[str] = set()
    for call in db.list_tool_calls(session_id, "skill_manage"):
        args = call.get("args") or {}
        if not isinstance(args, dict):
            continue
        if args.get("action") != "delete":
            continue
        name = args.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        # The key must be PRESENT (even "" is meaningful — an explicit prune). A missing
        # key means the model never declared an absorption target -> undeclared (dropped).
        target = args.get("absorbed_into")
        if "absorbed_into" not in args or not isinstance(target, str):
            dropped.add(name.strip())
            continue
        out[name.strip()] = {"into": target.strip(), "declared": True}
    if include_dropped:
        return out, sorted(dropped)
    return out


def extract_write_proposals(
    *,
    session_id: str,
    config: ScigentConfig | None = None,
) -> tuple[dict[str, str], set[str]]:
    """Capture the curator fork's UMBRELLA-BUILDING intent from the audit log (f7, SOFT-1325).

    Sibling of ``extract_delete_declarations``: where that reads the ``delete`` calls, this
    reads the ``create``/``patch`` calls the fork made (denied by the dry-run gate, args
    audited). ``skill_manage`` passes the umbrella body under ``args['body']`` for BOTH
    actions (``skills_runtime.skill_manage`` -> ``create_skill(body=...)`` / ``patch_skill(
    new_body=body)``), so the LLM-authored umbrella body is ``args['body']`` regardless.

    Returns ``(umbrella_bodies, created_this_run)``:
      - ``umbrella_bodies``: ``{skill_name: body}`` for every create/patch with a non-empty body
        (the captured LLM-authored body the deterministic replay will write).
      - ``created_this_run``: the set of names the fork proposed to CREATE — valid consolidation
        destinations even though they don't exist in the live tree yet (fed to
        ``classify_consolidations(created_this_run=...)``).
    """
    _ = config  # forward-compat: a future multi-partition get_state_db(config) keys here.
    db = get_state_db()
    bodies: dict[str, str] = {}
    created: set[str] = set()
    for call in db.list_tool_calls(session_id, "skill_manage"):
        args = call.get("args") or {}
        if not isinstance(args, dict):
            continue
        action = args.get("action")
        if action not in ("create", "patch"):
            continue
        name = args.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        body = args.get("body")
        if isinstance(body, str) and body.strip():
            bodies[name] = body
        if action == "create":
            created.add(name)
    return bodies, created


def classify_consolidations(
    *,
    declarations: dict[str, dict],
    surviving_names: set[str],
    created_this_run: set[str],
    config: ScigentConfig | None = None,
) -> dict[str, list[dict]]:
    """Classify each declared delete as a consolidation (merged into an umbrella) or a
    prune (no forwarding target), applying the f7 3-tier precedence (SOFT-1325).

    The fork's deletes carry an authoritative ``absorbed_into`` declaration (Tier 1). PR2's
    fork ALWAYS records that declaration (the prompt requires it), so Tiers 2 (the YAML
    ``consolidations:`` block) and 3 (substring heuristic) collapse to the prune fallthrough
    here — they are the donor's back-compat paths for older runs and are deliberately not
    wired in PR2 (YAGNI; the authoritative arg is always present). The structure they would
    decide is exactly what Tier 1 already decides.

    Rules (first match wins) per declared delete:
      1. ``into`` non-empty AND ``into`` in ``destinations`` AND ``into != name``
         -> consolidated into that umbrella.
      2. ``into == ""`` -> pruned (explicit prune).
      3. ``into == name`` (self-reference) -> pruned (a skill cannot absorb itself).
      4. ``into`` names a destination that does not exist (hallucinated umbrella)
         -> pruned (fall through; we never trust a dangling reference).

    ``destinations = surviving_names | created_this_run``. Returns
    ``{"consolidated": [{"name", "into"}], "pruned": [{"name"}]}``. Pinned skills are never
    in ``declarations`` (the candidate set excludes them upstream).
    """
    _ = config  # forward-compat: a future multi-partition lookup keys on config here.
    destinations = set(surviving_names) | set(created_this_run)
    consolidated: list[dict] = []
    pruned: list[dict] = []

    for name, dec in declarations.items():
        into = (dec.get("into") or "").strip()
        if into and into != name and into in destinations:
            consolidated.append({"name": name, "into": into})
        else:
            # "" (explicit prune), self-reference, or hallucinated umbrella all fall here.
            pruned.append({"name": name})

    return {"consolidated": consolidated, "pruned": pruned}


def build_consolidation_report(
    *,
    plan: dict[str, list[dict]],
    flagged: list[dict],
    applied: bool,
    model: str,
    project_id: str = "default",
    dropped: list[str] | None = None,
) -> dict:
    """Build the curator dry-run report from the classifier DIFF (f7, SOFT-1325).

    Counts come from ``plan`` (the deterministic classifier output), NEVER the model's
    self-report (decision #3). The ``flagged`` section is advisory — lifetime failure rate
    over a min-load floor, explicitly NOT a basis for auto-archive (recency drives archive,
    decision #13). ``dropped`` (M4) is the list of skill names whose delete was DROPPED for
    being undeclared (bare, no ``absorbed_into``) — when non-empty the report renders an
    advisory line so a human approver sees the model attempted N undeclared deletes (dropping
    is the safe direction, but silence would be misleading). Returns
    ``{"markdown": <str>, "counts": {...}, "plan": plan, "flagged": flagged, "dropped": [...]}``
    — the dict doubles as the ``run.json`` payload; ``markdown`` is the human-facing REPORT.md
    body.
    """
    dropped = dropped or []
    consolidated = plan.get("consolidated", [])
    pruned = plan.get("pruned", [])
    counts = {"consolidated": len(consolidated), "pruned": len(pruned), "flagged": len(flagged)}

    mode = "APPLIED" if applied else "DRY-RUN"
    lines: list[str] = [
        f"# Skill curator consolidation report ({mode})",
        "",
        f"- Mode: **{mode}**",
        f"- Project: `{project_id}`",
        f"- Model: `{model}`",
        f"- Proposed consolidations: {counts['consolidated']}",
        f"- Proposed prunes: {counts['pruned']}",
        "",
        "## Proposed consolidations (merge narrow siblings into an umbrella)",
    ]
    if consolidated:
        lines += [f"- `{e['name']}` -> `{e['into']}`" for e in consolidated]
    else:
        lines.append("- (none)")

    lines += ["", "## Proposed prunes (archive, no forwarding target)"]
    if pruned:
        lines += [f"- `{e['name']}`" for e in pruned]
    else:
        lines.append("- (none)")

    # M4 (honesty): only render this section when the model actually attempted undeclared
    # deletes — the safe action is to drop them, but a silent drop misleads the approver.
    if dropped:
        lines += [
            "",
            "## Dropped (undeclared) deletes",
            "_The model attempted these deletes WITHOUT an `absorbed_into` declaration "
            "(consolidate-vs-prune unknown). They are dropped, not applied — surfaced so you "
            "can see the attempt._",
        ]
        lines += [f"- `{name}`" for name in dropped]

    lines += [
        "",
        "## Flagged skills (advisory)",
        "_Lifetime failure rate over a minimum-load floor — NOT auto-archived. "
        "Recency, not failure rate, drives archival. Surface for human attention only._",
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

    lines += [
        "",
        "## Recovery",
        "Every retirement is a recoverable `archive_skill` move into `<root>/.archive/`, "
        "never a delete. Roll back the whole tree with the pre-run snapshot if needed.",
    ]

    return {
        "markdown": "\n".join(lines),
        "counts": counts,
        "plan": plan,
        "flagged": flagged,
        "dropped": dropped,
    }


def replay_consolidation_plan(
    *,
    plan: dict[str, list[dict]],
    umbrella_bodies: dict[str, str],
    scope: str = "project",
    config: ScigentConfig | None = None,
    user_id: str = "local",
    project_id: str = "default",
) -> dict[str, list[str]]:
    """Deterministically replay the classifier's plan against the live skill tree (f7,
    SOFT-1325). The LLM NEVER mutates — this Python replay is the only writer, and it runs
    only after human approval (``--apply``). No second LLM run.

    Order (load-bearing — never archive a sibling before its umbrella exists):
      1. For each umbrella named in ``plan['consolidated']``: ``create_skill`` if it does
         not exist, else ``patch_skill``, using the captured LLM-authored body from
         ``umbrella_bodies``. An umbrella with no captured body is skipped (and its siblings
         are NOT archived — recorded in ``errors``).
      2. Archive each consolidated sibling (``archive_skill`` — recoverable move).
      3. Archive each prune (``archive_skill``).

    Dedup by ``(action, name)``. All writes run under ``set_current_write_origin(
    AGENT_AUTHORED)`` so ``create_skill`` stamps the umbrella ``created_by=agent`` (a future
    curator pass can therefore re-curate it; ``patch_skill`` never re-stamps).

    Returns ``{"created", "patched", "archived", "errors"}`` (lists of skill names / messages).
    """
    config = config or ScigentConfig.from_env()
    consolidated = plan.get("consolidated", [])
    pruned = plan.get("pruned", [])

    # Defense-in-depth (f7 PR3 review): never archive a PINNED skill, even if the captured
    # plan names one. The candidate gather already excludes pinned upstream, but replay is a
    # public entrypoint applied from a captured plan — a skill could be pinned after the
    # dry-run, or a stale/forged plan could name it. Re-check against the live ``pinned`` flag
    # in the replay's scope (any provenance), and skip-with-error rather than archive.
    _db = get_state_db()
    user_id_int, project_id_int = resolve_ids(user_id, project_id)
    pinned_names = {
        r["name"]
        for r in _db.list_skill_usage(user_id_int=user_id_int, project_id_int=project_id_int)
        if r.get("pinned") and r.get("root") == scope and r.get("name")
    }

    created: list[str] = []
    patched: list[str] = []
    archived: list[str] = []
    errors: list[str] = []

    # Umbrellas in first-seen order; dedup siblings/prunes by name.
    umbrellas: list[str] = []
    for e in consolidated:
        into = e.get("into")
        if into and into not in umbrellas:
            umbrellas.append(into)

    token = set_current_write_origin(AGENT_AUTHORED)
    try:
        # 1. Umbrellas first (create-or-patch with the captured body).
        built_umbrellas: set[str] = set()
        for umb in umbrellas:
            body = umbrella_bodies.get(umb)
            if not body:
                errors.append(f"no captured body for umbrella {umb!r}; siblings not archived")
                continue
            target = manage._skills_root(config, scope, user_id, project_id) / umb / "SKILL.md"
            if target.exists():
                res = manage.patch_skill(umb, body, scope=scope, config=config, user_id=user_id, project_id=project_id)
                if res.get("ok"):
                    patched.append(umb)
                    built_umbrellas.add(umb)
                else:
                    errors.append(f"patch {umb!r} failed: {res.get('error')}")
            else:
                res = manage.create_skill(
                    umb,
                    body,
                    description=f"Umbrella skill: {umb}",
                    scope=scope,
                    config=config,
                    user_id=user_id,
                    project_id=project_id,
                )
                if res.get("ok"):
                    created.append(umb)
                    built_umbrellas.add(umb)
                else:
                    errors.append(f"create {umb!r} failed: {res.get('error')}")

        # 2. Archive consolidated siblings — only when their umbrella was built.
        seen_archive: set[str] = set()
        for e in consolidated:
            name = e.get("name")
            into = e.get("into")
            if not name or name in seen_archive:
                continue
            if not into:  # bare delete masquerading as a consolidation -> reject
                errors.append(f"reject bare delete (no umbrella) for {name!r}")
                continue
            if into not in built_umbrellas:
                errors.append(f"umbrella {into!r} not built; not archiving {name!r}")
                continue
            if name in pinned_names:
                errors.append(f"skip pinned skill {name!r} (consolidation not allowed)")
                continue
            seen_archive.add(name)
            res = manage.archive_skill(name, scope=scope, config=config, user_id=user_id, project_id=project_id)
            if res.get("ok"):
                archived.append(name)
            else:
                errors.append(f"archive {name!r} failed: {res.get('error')}")

        # 3. Prunes — archive with no forwarding target.
        for e in pruned:
            name = e.get("name")
            if not name or name in seen_archive:
                continue
            if name in pinned_names:
                errors.append(f"skip pinned skill {name!r} (prune not allowed)")
                continue
            seen_archive.add(name)
            res = manage.archive_skill(name, scope=scope, config=config, user_id=user_id, project_id=project_id)
            if res.get("ok"):
                archived.append(name)
            else:
                errors.append(f"archive {name!r} failed: {res.get('error')}")
    finally:
        reset_current_write_origin(token)

    return {"created": created, "patched": patched, "archived": archived, "errors": errors}


def _surviving_skill_names(config: ScigentConfig, user_id: str, project_id: str) -> set[str]:
    """Names of skills currently present in the project's agent-writable root — the set of
    valid consolidation destinations that already exist (the replay's create/patch target)."""
    root = manage._skills_root(config, "project", user_id, project_id)
    if not root.exists():
        return set()
    return {p.name for p in root.iterdir() if p.is_dir() and (p / "SKILL.md").exists()}


def _write_run_artifacts(config: ScigentConfig, project_id: str, report: dict, now: datetime) -> str:
    """Persist REPORT.md + run.json under project_dir(project_id_int)/.curator_runs/<utc-id>/.
    Per-project (sibling to .curator_backups). Returns the run directory path (str)."""
    run_id = now.strftime("%Y-%m-%dT%H-%M-%SZ")
    out = config.project_dir(project_id) / ".curator_runs" / run_id
    out.mkdir(parents=True, exist_ok=True)
    (out / "REPORT.md").write_text(report.get("markdown", ""), encoding="utf-8")
    payload = {k: v for k, v in report.items() if k != "markdown"}
    (out / "run.json").write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return str(out)


def run_consolidation_pass(
    *,
    config: ScigentConfig | None = None,
    user_id: str = "local",
    project_id: str = "default",
    host_session_id: str = "",
    apply: bool = False,
    approve=None,
    now: datetime | None = None,
) -> dict:
    """The shared f7 consolidation orchestrator (SOFT-1325) — driven by the CLI ``run`` and
    the no-daemon post-turn trigger. ALWAYS spawns at most ONE read-only fork.

    Flow: bump the schedule clock (decision: at pass START) -> gather agent-created candidates
    -> (if any) spawn the always-read-only fork and build the candidate prompt -> read the
    fork's delete declarations + create/patch bodies back from ``tool_audit`` -> classify
    (3-tier) -> build the report-by-diff -> write REPORT.md + run.json. The LLM never mutates.

    Mutations (apply=True only) are gated behind ``approve(report) -> bool`` and run AFTER the
    report: snapshot -> Layer A (apply_automatic_transitions) -> deterministic replay. If
    ``approve`` returns False, NOTHING mutates (``aborted=True``). When ``approve`` is None and
    ``apply`` is True, the pass proceeds (programmatic apply, e.g. tests/automation that already
    decided). The trigger calls with ``apply=False`` (never mutates).

    Returns ``{ok, ran_fork, plan, report, report_path, fork_error, transitions, snapshot,
    replay, applied, aborted}`` and is best-effort about the schedule write (never raises on it).
    """
    config = config or ScigentConfig.from_env()
    now = now or datetime.now(timezone.utc)
    from scigent.skills import curator_schedule  # local: keep schedule optional + avoid cycles

    # Bump the per-project cadence clock at pass START (decision #6). Best-effort.
    try:
        curator_schedule.mark_run_started(config=config, project_id=project_id, now=now)
    except Exception:  # noqa: BLE001
        logger.debug("curator schedule bump failed", exc_info=True)

    db = get_state_db()
    user_id_int, project_id_int = resolve_ids(user_id, project_id)
    # Candidate set = agent-authored, NON-pinned, PROJECT-scope skills only.
    #   - pinned: a user's explicit "never touch" safeguard — mirrors Layer A
    #     (apply_automatic_transitions skips pinned). The fork must never be offered a pinned
    #     skill as a consolidation/prune target.
    #   - root == "project": the survivor-scan (_surviving_skill_names) and the replay are
    #     project-scoped by design, so a user-scope candidate could be proposed but never
    #     applied (a silent replay error + a misleading report). Exclude it at the source.
    candidates = [
        r
        for r in db.list_skill_usage(user_id_int=user_id_int, project_id_int=project_id_int, created_by="agent")
        if r.get("root") == "project" and not r.get("pinned")
    ]

    plan: dict = {"consolidated": [], "pruned": []}
    dropped: list[str] = []
    umbrella_bodies: dict[str, str] = {}
    fork_error: str | None = None
    ran_fork = False

    if candidates:
        ran_fork = True
        # SOFT-3175: THIS pass's partition, not the process default. The candidate rows already
        # come from ``list_skill_usage(user_id_int, project_id_int)``, so a default-pinned index
        # described them from the wrong project — every project-scoped candidate outside
        # ``default`` resolved to no entry and reached the fork as a bare name with no description.
        idx = get_skills_index(config, user_id=user_id, project_id=project_id)
        cand_lines = []
        for row in candidates:
            nm = row.get("name")
            if not nm:
                continue
            entry = idx.get(nm)
            desc = (getattr(entry, "description", "") or "") if entry else ""
            cand_lines.append(f"- {nm} — {desc}" if desc else f"- {nm}")
        candidate_block = "\n".join(cand_lines) or "(none)"
        prompt = (
            f"{CURATOR_REVIEW_PROMPT}\n\n"
            f"## Candidate skills (agent-created — these are the ones to consolidate)\n"
            f"{candidate_block}\n"
        )

        from scigent.kernel.bg_review import spawn_consolidation_fork  # local: avoid kernel cycle

        fork = spawn_consolidation_fork(
            config=config,
            host_session_id=host_session_id,
            user_id=user_id,
            project_id=project_id,
            prompt=prompt,
        )
        fork_error = fork.get("error")
        fork_sid = fork.get("session_id")
        if fork_sid:
            declarations, dropped = extract_delete_declarations(session_id=fork_sid, include_dropped=True)
            umbrella_bodies, created_this_run = extract_write_proposals(session_id=fork_sid)
            surviving = _surviving_skill_names(config, user_id, project_id)
            plan = classify_consolidations(
                declarations=declarations,
                surviving_names=surviving,
                created_this_run=created_this_run,
            )

    flagged = flagged_skills(user_id=user_id, project_id=project_id)  # resolves internally
    report = build_consolidation_report(
        plan=plan,
        flagged=flagged,
        applied=False,  # report is the PROPOSAL at build time
        model=config.curator_model,
        project_id=project_id,
        dropped=dropped,
    )
    report_path = _write_run_artifacts(config, project_id, report, now)
    try:
        curator_schedule.set_last_report_path(config=config, project_id=project_id, path=report_path)
    except Exception:  # noqa: BLE001
        logger.debug("curator schedule report-path write failed", exc_info=True)

    transitions = None
    snapshot = None
    replay = None
    aborted = False
    applied = False

    if apply:
        if approve is not None and not approve(report):
            aborted = True
        else:
            from scigent.skills import curator_backup  # local: optional dep

            snap = curator_backup.snapshot_skills(config=config, project_id=project_id, reason="pre-curator-apply")
            snapshot = str(snap) if snap else None
            transitions = apply_automatic_transitions(user_id=user_id, project_id=project_id, now=now, config=config)
            replay = replay_consolidation_plan(
                plan=plan,
                umbrella_bodies=umbrella_bodies,
                scope="project",
                config=config,
                user_id=user_id,
                project_id=project_id,
            )
            applied = True

    return {
        "ok": True,
        "ran_fork": ran_fork,
        "plan": plan,
        "report": report,
        "report_path": report_path,
        "fork_error": fork_error,
        "transitions": transitions,
        "snapshot": snapshot,
        "replay": replay,
        "applied": applied,
        "aborted": aborted,
    }
