"""Top-level CLI — ``scigent`` entry point.

Admin and inspection commands only: there is no terminal chat UI (``chat``/``ask`` were removed —
SCIGENT is used through the desktop app). Subcommands include:
- ``scigent doctor`` — health check
- ``scigent tools list`` — list registered tools
- ``scigent skills list`` — list registered skills
- ``scigent projects list`` — list your projects and the identities ``--project-id`` takes
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import typer
from rich.console import Console, Group
from rich.markup import escape
from rich.table import Table
from rich.text import Text
from sqlalchemy import text as _sa_text

from scigent import resolve_ids
from scigent.config import ScigentConfig
from scigent.onboarding import init_interactive, load_env_file, maybe_autoload_env, run_doctor, write_env_file
from scigent.reasoning.query import explain_turn, list_traces
from scigent.schedulers.api import cancel_campaign, list_campaigns, status_campaign
from scigent.skills.index import get_skills_index
from scigent.state.db import get_state_db
from scigent.tools.registry import get_tools_registry

# Auto-load credentials from ~/.scigent_v2/.env on every CLI invocation.
# Safe no-op if the file doesn't exist (user hasn't run `scigent init` yet).
maybe_autoload_env()


def _version_callback(value: bool) -> None:
    if value:
        import scigent as _scigent

        console.print(f"scigent v{_scigent.__version__}")
        raise typer.Exit()


app = typer.Typer(no_args_is_help=True, add_completion=False, help="SCIGENT v2 — Autonomous Research Agent")


@app.callback()
def _main(
    version: bool = typer.Option(
        False, "--version", "-V", callback=_version_callback, is_eager=True, help="Show version and exit"
    ),
) -> None:
    """SCIGENT v2 — Autonomous Research Agent."""


tools_app = typer.Typer(no_args_is_help=True, help="Tools registry inspection")
skills_app = typer.Typer(no_args_is_help=True, help="Skills index inspection")
findings_app = typer.Typer(no_args_is_help=True, help="Findings store — search + list discoveries")
reasoning_app = typer.Typer(no_args_is_help=True, help="Reasoning cache — explain past turns")
campaign_app = typer.Typer(no_args_is_help=True, help="Autonomous campaigns — list, status, cancel")
role_app = typer.Typer(no_args_is_help=True, help="Install role marker (user) — recorded in runtime metadata")
delegation_app = typer.Typer(no_args_is_help=True, help="Delegation lineage — inspect fan-out trees")
vault_app = typer.Typer(no_args_is_help=True, help="Session-note vault — opt-in export at session close (SOFT-1597)")
worktree_app = typer.Typer(no_args_is_help=True, help="Per-worktree isolation — private home and state DB per branch")
projects_app = typer.Typer(
    no_args_is_help=True, help="Projects — list, create, rename and delete your projects (`--project-id` ids)"
)
app.add_typer(tools_app, name="tools")
app.add_typer(skills_app, name="skills")
app.add_typer(findings_app, name="findings")
app.add_typer(reasoning_app, name="reasoning")
app.add_typer(campaign_app, name="campaign")
app.add_typer(role_app, name="role")
app.add_typer(delegation_app, name="delegation")
app.add_typer(vault_app, name="vault")
app.add_typer(worktree_app, name="worktree")
app.add_typer(projects_app, name="projects")

#: Help for every option that takes a project partition. It names the IDENTITY rather than the
#: label because since the identity/label split a project created through the UI is a 6-hex id
#: (``a3f9c2``) that a user has never seen — before the split the two were the same string and
#: typing the project's name was enough. Pointing at ``scigent projects list`` is the whole reason
#: that command exists: it is the only place a human can read an identity off.
_PROJECT_ID_HELP = "Project IDENTITY (e.g. a3f9c2, or default) — not its label; see `scigent projects list`"


@vault_app.command("init")
def vault_init(
    path: Path | None = typer.Argument(None, help="Vault root directory (default: <SCIGENT_HOME>/vault)"),
) -> None:
    """Enable the session-note vault: set SCIGENT_VAULT in the env file and create the directory."""
    cfg = ScigentConfig.from_env()
    vault = (path or cfg.scigent_home / "vault").expanduser().absolute()
    if vault.exists() and not vault.is_dir():
        console.print(f"[red]Error:[/red] {vault} exists and is not a directory — pick a different vault path.")
        raise typer.Exit(1)
    vault.mkdir(parents=True, exist_ok=True)
    values = load_env_file(cfg)
    values["SCIGENT_VAULT"] = str(vault)
    written = write_env_file(values, config=cfg)
    console.print(f"SCIGENT_VAULT set to [cyan]{vault}[/cyan] in {written}")
    console.print(
        "[yellow]Note:[/yellow] session notes include the unfiltered raw transcript — "
        "keep this directory private (not cloud/git-synced)."
    )


@worktree_app.command("init")
def worktree_init(
    path: Path | None = typer.Argument(None, help="Worktree root (default: current directory)"),
    force: bool = typer.Option(False, "--force", help="Regenerate an existing .env instead of refusing"),
    create_db: bool = typer.Option(True, "--create-db/--no-create-db", help="Create the state DB in the cluster"),
) -> None:
    """Give this worktree a private SCIGENT_HOME and state database.

    Writes a ``.env`` at the worktree root. ``import scigent`` walks CWD upward for that file
    before reading ``SCIGENT_HOME``, so isolation is live immediately — no ``source`` step and no
    shell hook.
    """
    from scigent.worktree import provision

    target = (path or Path.cwd()).resolve()
    if not target.is_dir():
        console.print(f"[red]Error:[/red] {target} is not a directory.")
        raise typer.Exit(1)
    try:
        result = provision(target, cfg=ScigentConfig.from_env(), create_state_db=create_db, overwrite=force)
    except (FileExistsError, ValueError) as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc
    except Exception as exc:  # noqa: BLE001 — a provisioning failure must read as a message, not a traceback
        console.print(f"[red]Provisioning failed:[/red] {exc}")
        raise typer.Exit(1) from exc

    iso = result.isolation
    table = Table(title=f"worktree isolated — {iso.slug}", show_lines=False)
    table.add_column("resource", style="bold")
    table.add_column("value")
    table.add_column("status", justify="center")
    table.add_row("env file", str(iso.env_file), "written")
    table.add_row("SCIGENT_HOME", str(iso.scigent_home), "created" if result.home_created else "existing")
    table.add_row("state DB", iso.state_db, "created" if result.state_db_created else "existing")
    table.add_row("vault", str(iso.vault), "created")
    console.print(table)
    if result.inherited_keys:
        console.print(f"inherited {len(result.inherited_keys)} credential keys: {', '.join(result.inherited_keys)}")
    else:
        console.print("[yellow]no credentials inherited[/yellow] — no .env found above this worktree")
    console.print("\nnext: [bold]scigent doctor[/bold] (migrates the new state DB to this branch's Alembic head)")


@worktree_app.command("status")
def worktree_status() -> None:
    """Show which home and databases the current directory resolves to."""
    from scigent.worktree import isolation_status, overridden_env_keys

    cfg = ScigentConfig.from_env()
    ok, detail = isolation_status(cfg)
    table = Table(title="worktree isolation", show_lines=False)
    table.add_column("setting", style="bold")
    table.add_column("value")
    table.add_row("cwd", str(Path.cwd()))
    table.add_row("SCIGENT_HOME", str(cfg.scigent_home))
    table.add_row("state DB", cfg.db_name)
    table.add_row("schema", cfg.db_schema)
    console.print(table)
    console.print(f"{'[green]✓[/green]' if ok else '[red]✗[/red]'} {detail}")
    # The autoload merges .env with `setdefault`, so a stale shell export wins and silently
    # un-isolates an otherwise correctly provisioned worktree. Name the overridden keys.
    for var in sorted(overridden_env_keys()):
        console.print(f"[yellow]note:[/yellow] ${var} is set in the environment and overrides the .env")


@worktree_app.command("teardown")
def worktree_teardown(
    path: Path | None = typer.Argument(None, help="Worktree root (default: current directory)"),
    drop_databases: bool = typer.Option(True, "--drop-databases/--keep-databases", help="Drop the state database"),
    remove_home: bool = typer.Option(
        False, "--remove-home", help="Also delete the private SCIGENT_HOME (reports + artifacts live there)"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt"),
) -> None:
    """Drop a worktree's databases. Run before ``git worktree remove``."""
    from scigent.worktree import isolation_for, teardown

    target = (path or Path.cwd()).resolve()
    iso = isolation_for(target)
    if not yes:
        what = iso.state_db if drop_databases else "(no databases)"
        if remove_home:
            what += f" and {iso.scigent_home}"
        console.print(f"About to permanently delete: [bold]{what}[/bold]")
        if not typer.confirm("Proceed?"):
            console.print("aborted")
            raise typer.Exit(1)
    result = teardown(target, drop_databases=drop_databases, remove_home=remove_home, cfg=ScigentConfig.from_env())
    for name in result.dropped:
        console.print(f"dropped [cyan]{name}[/cyan]")
    for name in result.absent:
        console.print(f"[dim]absent  {name}[/dim]")
    if result.home_removed:
        console.print(f"removed [cyan]{iso.scigent_home}[/cyan]")
    elif iso.scigent_home.exists():
        console.print(f"[dim]kept    {iso.scigent_home} (pass --remove-home to delete)[/dim]")


@worktree_app.command("reap")
def worktree_reap(
    apply: bool = typer.Option(False, "--apply", help="Actually drop them (default: dry run)"),
) -> None:
    """List (or drop) worktree databases whose worktree no longer exists."""
    from scigent.worktree import drop_database, find_orphans

    # TEMPORARY KILL SWITCH — repo-identity fix in progress on this branch.
    #
    # `find_orphans` resolves live worktrees via `git worktree list` in the CWD's repository, but
    # database names carry no repo component. Run from ANY other git repo, every `scigent_wt_*`
    # database on the cluster is classified as orphaned and dropped with
    # `WITH (FORCE)`, terminating live sessions mid-transaction. Verified read-only from an
    # unrelated repo: it would have dropped two live worktree databases. The scigent_dev skill tells
    # developers to run this routinely, so it stays disabled until names carry a repo identity.
    console.print(
        "[red]`scigent worktree reap` is temporarily disabled.[/red]\n"
        "It resolves live worktrees from the CURRENT repository, but database names carry no repo "
        "identity — so running it from any other git repo would drop live worktree databases.\n"
        "Use [bold]scigent worktree teardown[/bold] from inside a worktree instead; it only ever "
        "touches that worktree's own database."
    )
    raise typer.Exit(1)

    cfg = ScigentConfig.from_env()
    orphans = find_orphans(Path.cwd(), cfg=cfg)
    if not orphans:
        console.print("[green]✓[/green] no orphaned worktree databases")
        return
    table = Table(title=f"orphaned worktree databases ({len(orphans)})", show_lines=False)
    table.add_column("database", style="bold")
    table.add_column("size", justify="right")
    for orphan in orphans:
        table.add_row(orphan.database, f"{orphan.size_mb:.1f} MB")
    console.print(table)
    total = sum(o.size_bytes for o in orphans) / 1e6
    if not apply:
        console.print(f"\n{total:.1f} MB reclaimable — re-run with [bold]--apply[/bold] to drop them")
        return
    for orphan in orphans:
        drop_database(orphan.database, cfg=cfg)
        console.print(f"dropped [cyan]{orphan.database}[/cyan]")
    console.print(f"\nreclaimed {total:.1f} MB")


livetest_app = typer.Typer(
    no_args_is_help=True, help="Live-test harness — drive real scigent in-process and capture a report (SOFT-1761)"
)
app.add_typer(livetest_app, name="livetest")

curator_app = typer.Typer(
    no_args_is_help=True, help="Skill curator — consolidate/prune the agent-authored skill library (f7)"
)
skills_app.add_typer(curator_app, name="curator")


@delegation_app.command("tree")
def delegation_tree(
    session_id: str | None = typer.Argument(
        None, help="Root session id (default: the most recent session that fanned out)"
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit the tree as JSON instead of a table"),
) -> None:
    """Render the delegation tree rooted at SESSION_ID (h7, SOFT-1514).

    Walks ``parent_session_id`` down from the root, showing per-node persona, cost, tool count,
    status, and duration. With no argument, uses the most recent delegating session.

    The implicit root is scoped to the caller's ``users`` row read through :func:`_local_user_id`,
    NOT ``get_profile().user_id_int`` — see that helper for why the profile's id is 1 here whatever
    the DB says. An unresolvable ``local`` owns no sessions, so it takes the same "no delegation
    found" exit as a user who has never fanned out.
    """
    from scigent.delegation.query import build_delegation_tree, latest_delegating_session, tree_to_dict

    db = get_state_db()  # module-level accessor (cli.py:33) — patchable in tests
    user_id_int = _local_user_id()
    root_id = session_id
    if root_id is None and user_id_int is not None:
        root_id = latest_delegating_session(db, user_id_int)
    tree = build_delegation_tree(db, root_id) if root_id else None
    if tree is None:
        if json_out:
            typer.echo("null")
        else:
            typer.echo("no delegation found")
        return
    if json_out:
        typer.echo(json.dumps(tree_to_dict(tree), indent=2))
        return
    console.print(_render_delegation_tree(tree))


# status -> (glyph, rich style). 'active' = still-running / never-stamped (e.g. the host root). Plain
# colour names, not theme names, so the module's unthemed ``console`` can print them.
_TREE_GLYPH: dict[str, tuple[str, str]] = {
    "completed": ("✓", "green"),
    "timeout": ("⏱", "yellow"),
    "stopped": ("⏹", "yellow"),
    "error": ("✗", "red"),
    "active": ("●", "dim"),
}


def _walk_delegation_tree(node, prefix: str, is_last: bool, rows: list, totals: dict) -> None:  # noqa: ANN001
    if node.depth == 0:
        connector, child_prefix = "", ""
    else:
        connector = prefix + ("└─" if is_last else "├─")
        child_prefix = prefix + ("   " if is_last else "│  ")

    glyph, style = _TREE_GLYPH.get(node.status, ("●", "dim"))
    label = Text(f"{connector}{glyph} ", style=style)
    label.append(node.persona, style="bold")
    label.append(f"  {node.session_id[:6]}", style="dim")

    is_host = node.depth == 0
    cost = "—" if is_host else f"${node.cost_usd:.2f}"
    tools = "—" if is_host else str(node.tool_count)
    dur = "—" if node.duration_s is None else f"{node.duration_s:.1f}s"
    rows.append((label, cost, tools, Text(node.status, style=style), dur))

    if not is_host:
        totals["n"] += 1
        totals["cost"] += node.cost_usd
        totals["tools"] += node.tool_count
        if node.status == "timeout":
            totals["timeouts"] += 1
    totals["max_depth"] = max(totals["max_depth"], node.depth)

    for i, child in enumerate(node.children):
        _walk_delegation_tree(child, child_prefix, i == len(node.children) - 1, rows, totals)


def _render_delegation_tree(root) -> Group:  # noqa: ANN001 — scigent.delegation.query.DelegationNode
    """Render a delegation tree as a tree-guided table + summary footer (h7, SOFT-1514, the "C" layout).

    PURE — takes the ``DelegationNode`` built by ``scigent.delegation.query`` and returns a rich
    renderable; no I/O. ``scigent delegation tree`` is its only consumer.
    """
    rows: list = []
    totals = {"n": 0, "cost": 0.0, "tools": 0, "timeouts": 0, "max_depth": 0}
    _walk_delegation_tree(root, "", True, rows, totals)

    table = Table(show_edge=False, box=None, pad_edge=False, expand=False)
    table.add_column("NODE")
    table.add_column("COST", justify="right")
    table.add_column("TOOLS", justify="right")
    table.add_column("STATUS")
    table.add_column("DUR", justify="right")
    for row in rows:
        table.add_row(*row)

    footer = Text(
        f"Σ {totals['n']} children · ${totals['cost']:.2f} · {totals['tools']} tools · "
        f"{totals['timeouts']} timeouts · max depth {totals['max_depth']}",
        style="dim",
    )
    return Group(table, footer)


console = Console()


def _resolve_project_or_exit(project_id: str) -> tuple[int, int]:
    """Resolve a ``--project-id`` IDENTITY to its ``(user_id_int, project_id_int)``, or exit 1.

    Every command taking ``--project-id`` goes through here BEFORE it touches the filesystem.
    ``ScigentConfig.project_dir(project_id)`` is a pure filesystem key — it mkdirs whatever string it
    is handed and validates nothing — so before this check a user who typed their project's LABEL
    (``-p Oncology``, the string the UI shows) got ``~/.scigent_v2/projects/Oncology/``: a directory
    belonging to no project. ``curator_schedule`` swallows the resulting ``FileNotFoundError`` and
    returns defaults, so ``status`` printed a plausible "never run / 0 flagged / no backups" and
    ``pause`` wrote a state file into that orphan directory. Pre-split this could not happen —
    identity WAS the label, so the label resolved.

    Resolution is ``scigent.resolve_ids`` (read-only, never mints a partition), which matches on
    ``projects.name`` — the IDENTITY. So the reserved ``'default'`` and a grandfathered project
    whose identity IS a human name both resolve exactly as before; only a label that is not also an
    identity is refused. The message names ``scigent projects list`` because since the split that is
    the only surface where a human can read an identity off.
    """
    user_id_int, project_id_int = resolve_ids("local", project_id)
    if user_id_int is None or project_id_int is None:
        console.print(
            f"[red]no such project '{project_id}'[/red] — `--project-id` takes a project's identity "
            "(see [bold]scigent projects list[/bold]); a partition is created on its first session"
        )
        raise typer.Exit(code=1)
    return user_id_int, project_id_int


def _local_user_id() -> int | None:
    """The ``users`` row id of the CLI's caller (``'local'``), or ``None`` if it has no row yet.

    THE read for every user-scoped CLI command, and deliberately not ``get_profile().user_id_int``.
    A profile's integer ids are resolved in place by ``ScigentAgent.__init__``, and a bare CLI process
    (``scigent findings search``, ``scigent campaign list``, ``scigent delegation tree``)
    never constructs one — so that field is its dataclass DEFAULT of 1, a value nothing checked
    against the ``users`` table. On a shared Postgres the seed's ``ON CONFLICT DO NOTHING`` can skip
    and the freshly-minted ``local`` row land at another id (``scigent/gateway/runner.py`` documents the
    same hazard for ``recent_sessions``), so those commands read a STRANGER's findings/campaigns/
    delegation trees, or none of the caller's own.

    ``resolve_ids`` is the same read-only lookup ``scigent projects list`` and ``_resolve_project_or_exit``
    resolve through; it never mints a row, so a CLI read cannot register a partition. Only the user
    half is used here — ``'default'`` is passed because the signature requires a project and every
    caller of this helper is scoped by user alone (findings and campaigns are per-user, cross-project
    lenses). ``None`` means the ``local`` row does not exist yet, which is reachable for real on a DB
    whose seed skipped and where no session has run; each caller must then produce its EMPTY result
    (never a query with the scope silently dropped — ``list_campaigns(user_id_int=None)`` returns
    every user's campaigns).
    """
    user_id_int, _ = resolve_ids("local", "default")
    return user_id_int


def _persona_or_exit(persona: str | None) -> str | None:
    """Validate ``--persona`` against the agents registry, exiting 2 on a typo (SOFT-1919).

    Used by ``livetest run`` so an unknown ``--persona`` fails loudly (the loader validates
    suite-file personas the same way).
    """
    from scigent.agents.registry import validate_persona

    try:
        return validate_persona(persona)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc


@tools_app.command("list")
def tools_list() -> None:
    """List registered tools."""
    reg = get_tools_registry()
    table = Table(title="Tools Registry")
    for col in ["name", "category", "compute_class", "always_available", "impl"]:
        table.add_column(col)
    for m in reg.list_all():
        table.add_row(m.name, m.category, m.compute_class, str(m.always_available), m.impl)
    console.print(table)


@tools_app.command("inventory")
def tools_inventory(
    output_format: str = typer.Option("md", "--format", "-f", help="Output format: md | csv"),
    write: Path | None = typer.Option(None, "--write", help="Regenerate the committed keep-list CSV at PATH"),
) -> None:
    """Per-tool inventory (SOFT-1580): family taxonomy, impl status, token cost, keep/merge/drop.

    ``--format csv`` prints the env-invariant committed columns; ``md`` (default) prints a human
    summary + table. ``--write PATH`` regenerates the committed keep-list CSV (e.g.
    ``docs/tools/keep_list.csv``) — an explicit action, never a side effect of plain inspection.
    """
    from scigent.tools.inventory import build_inventory, reconcile_counts, render_csv, render_md

    if output_format not in ("md", "csv"):
        raise typer.BadParameter("--format must be 'md' or 'csv'")

    reg = get_tools_registry()
    rows = build_inventory(reg)

    if write is not None:
        write.parent.mkdir(parents=True, exist_ok=True)
        write.write_text(render_csv(rows), encoding="utf-8")
        console.print(f"[green]wrote {len(rows)} rows to {write}[/green]")
        return

    if output_format == "csv":
        # print() not console.print() — keep the CSV byte-clean (no rich markup/wrapping).
        print(render_csv(rows), end="")
        return

    counts = reconcile_counts(reg, rows)
    env = rows[0].env if rows else ""
    console.print(render_md(rows), markup=False, highlight=False)
    console.print(
        f"\ncounts — fs_glob={counts.fs_glob} registry_loaded={counts.registry_loaded} "
        f"to_tool_spec_survivors={counts.tool_spec_survivors} expected={counts.expected} "
        f"duplicates={counts.duplicates}\nmeasured in: {env}"
    )


@skills_app.command("list")
def skills_list() -> None:
    """List registered skills."""
    idx = get_skills_index(user_id="local", project_id="default")
    entries = idx.list_all()
    if not entries:
        console.print("[dim]no skills bundled yet (Plan 07 content migration)[/dim]")
        return
    table = Table(title="Skills Index")
    for col in ["name", "slash", "domain", "description"]:
        table.add_column(col)
    for s in entries:
        table.add_row(s.name, s.slash or "", s.domain, s.description[:80])
    console.print(table)


@curator_app.command("status")
def curator_status(project_id: str = typer.Option("default", "--project-id", "-p", help=_PROJECT_ID_HELP)) -> None:
    """Show the curator schedule (last run, count, paused, next-eligible), flagged skills, and backups."""
    from scigent.skills import curator, curator_backup, curator_schedule

    _resolve_project_or_exit(project_id)
    cfg = ScigentConfig.from_env()
    state = curator_schedule.load_state(config=cfg, project_id=project_id)
    nxt = curator_schedule.next_eligible_at(config=cfg, project_id=project_id)
    console.print(f"[bold]Curator schedule[/bold] (project `{project_id}`)")
    console.print(f"- last run: {state['last_run_at'] or '(never)'}")
    console.print(f"- run count: {state['run_count']}")
    console.print(f"- paused: {state['paused']}")
    console.print(f"- next auto-eligible: {nxt.isoformat() if nxt else '(after first turn seeds the clock)'}")
    console.print(f"- last report: {state['last_report_path'] or '(none)'}")

    flagged = curator.flagged_skills(user_id="local", project_id=project_id)
    console.print(
        f"\n[bold]Flagged skills[/bold] (advisory — lifetime failure rate, NOT auto-archived): {len(flagged)}"
    )
    for f in flagged:
        loads = f.get("load_count") or 0
        fails = f.get("failure_count") or 0
        rate = (fails / loads) if loads else 0.0
        console.print(f"  - {f.get('root', '?')}/{f.get('name', '?')} — {fails}/{loads} ({rate:.0%})")

    console.print("\n[bold]Backups[/bold]")
    console.print(curator_backup.summarize_backups(config=cfg, project_id=project_id))


@curator_app.command("run")
def curator_run(
    project_id: str = typer.Option("default", "--project-id", "-p", help=_PROJECT_ID_HELP),
    apply: bool = typer.Option(False, "--apply", help="Apply the proposed plan after approval (default: report-only)"),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Skip the interactive confirm (required for --apply in a non-TTY)"
    ),
) -> None:
    """Run the curator consolidation pass. Default = dry-run (report only). --apply replays the
    approved plan (interactive y/N on a TTY; --yes for non-interactive)."""
    from scigent.skills import curator

    _resolve_project_or_exit(project_id)
    cfg = ScigentConfig.from_env()
    if not apply:
        out = curator.run_consolidation_pass(
            config=cfg,
            project_id=project_id,
            host_session_id="cli",
            apply=False,
        )
        console.print(out["report"]["markdown"])
        console.print(f"\n[dim]report written to {out['report_path']}[/dim]")
        return

    # Decision #2: --apply needs explicit confirmation. In a non-TTY (no prompt possible)
    # --yes is mandatory; abort BEFORE spawning the pass rather than fork a doomed apply.
    if not yes and not sys.stdin.isatty():
        console.print("[red]--apply needs confirmation: re-run with --yes (no TTY to prompt).[/red]")
        raise typer.Exit(code=1)

    def _approve(report: dict) -> bool:
        console.print(report.get("markdown", ""))
        if yes:
            return True
        return typer.confirm("Apply this consolidation plan?")

    out = curator.run_consolidation_pass(
        config=cfg,
        project_id=project_id,
        host_session_id="cli",
        apply=True,
        approve=_approve,
    )
    if out["aborted"]:
        console.print("[yellow]aborted — nothing was applied.[/yellow]")
        raise typer.Exit(code=1)
    rp = out.get("replay") or {}
    console.print(
        f"[green]applied[/green] — created {len(rp.get('created', []))}, "
        f"patched {len(rp.get('patched', []))}, archived {len(rp.get('archived', []))}."
    )
    for err in rp.get("errors", []):
        console.print(f"[yellow]  ! {err}[/yellow]")


@curator_app.command("pause")
def curator_pause(project_id: str = typer.Option("default", "--project-id", "-p", help=_PROJECT_ID_HELP)) -> None:
    """Pause the automatic post-turn curator trigger for this project."""
    from scigent.skills import curator_schedule

    _resolve_project_or_exit(project_id)
    curator_schedule.set_paused(config=ScigentConfig.from_env(), project_id=project_id, paused=True)
    console.print(f"curator [bold]paused[/bold] for project `{project_id}`")


@curator_app.command("resume")
def curator_resume(project_id: str = typer.Option("default", "--project-id", "-p", help=_PROJECT_ID_HELP)) -> None:
    """Resume the automatic post-turn curator trigger for this project."""
    from scigent.skills import curator_schedule

    _resolve_project_or_exit(project_id)
    curator_schedule.set_paused(config=ScigentConfig.from_env(), project_id=project_id, paused=False)
    console.print(f"curator [bold]resumed[/bold] for project `{project_id}`")


@curator_app.command("pin")
def curator_pin(
    name: str = typer.Argument(..., metavar="NAME", help="Skill name to pin (exempt from auto-transitions)"),
    scope: str = typer.Option("project", "--scope", help="project | user"),
    project_id: str = typer.Option("default", "--project-id", "-p", help=_PROJECT_ID_HELP),
) -> None:
    """Pin a skill so the curator never auto-ages, consolidates, or prunes it."""
    # A user who typed the project's LABEL is refused here, since --project-id resolves the
    # IDENTITY; the helper names the command that prints it rather than leaving them guessing.
    user_id_int, project_id_int = _resolve_project_or_exit(project_id)
    get_state_db().set_skill_pinned(
        user_id_int=user_id_int, project_id_int=project_id_int, root=scope, name=name, pinned=True
    )
    console.print(f"pinned [bold]{name}[/bold] ({scope})")


@curator_app.command("unpin")
def curator_unpin(
    name: str = typer.Argument(..., metavar="NAME", help="Skill name to unpin"),
    scope: str = typer.Option("project", "--scope", help="project | user"),
    project_id: str = typer.Option("default", "--project-id", "-p", help=_PROJECT_ID_HELP),
) -> None:
    """Unpin a skill (re-expose it to curator auto-transitions)."""
    # Same refusal as `pin` — see there.
    user_id_int, project_id_int = _resolve_project_or_exit(project_id)
    get_state_db().set_skill_pinned(
        user_id_int=user_id_int, project_id_int=project_id_int, root=scope, name=name, pinned=False
    )
    console.print(f"unpinned [bold]{name}[/bold] ({scope})")


@curator_app.command("archive")
def curator_archive(
    name: str = typer.Argument(..., metavar="NAME", help="Skill name to archive (recoverable)"),
    scope: str = typer.Option("project", "--scope", help="project | user"),
    project_id: str = typer.Option("default", "--project-id", "-p", help=_PROJECT_ID_HELP),
) -> None:
    """Manually archive a skill (recoverable move into <root>/.archive/)."""
    from scigent.skills import manage

    # `--scope project` selects WHICH ROOT, not which project: without a partition this archived
    # from `default` whatever project the skill actually lived in (SOFT-3175). Resolved first, so a
    # label or a typo is refused before anything is moved on disk.
    _resolve_project_or_exit(project_id)
    res = manage.archive_skill(name, scope=scope, config=ScigentConfig.from_env(), project_id=project_id)
    if res.get("ok"):
        console.print(f"archived [bold]{name}[/bold] -> {res.get('archived_to')}")
    else:
        console.print(f"[red]{res.get('error', 'archive failed')}[/red]")
        raise typer.Exit(code=1)


@curator_app.command("prune")
def curator_prune(
    name: str = typer.Argument(..., metavar="NAME", help="Skill name to prune (archive, no forwarding target)"),
    reason: str = typer.Option("", "--reason", "-r", help="REQUIRED — why this skill is being pruned"),
    scope: str = typer.Option("project", "--scope", help="project | user"),
    project_id: str = typer.Option("default", "--project-id", "-p", help=_PROJECT_ID_HELP),
) -> None:
    """Prune a skill (recoverable archive). A reason is REQUIRED (a bare prune is rejected)."""
    if not reason.strip():
        console.print("[red]prune requires --reason (a bare prune is rejected — say why).[/red]")
        raise typer.Exit(code=1)
    from scigent.skills import manage

    # Partition-scoped for the same reason as `archive` above (SOFT-3175).
    _resolve_project_or_exit(project_id)
    res = manage.archive_skill(name, scope=scope, config=ScigentConfig.from_env(), project_id=project_id)
    if res.get("ok"):
        console.print(f"pruned [bold]{name}[/bold] ({reason!r}) -> {res.get('archived_to')}")
    else:
        console.print(f"[red]{res.get('error', 'prune failed')}[/red]")
        raise typer.Exit(code=1)


@curator_app.command("backup")
def curator_backup_cmd(
    project_id: str = typer.Option("default", "--project-id", "-p", help=_PROJECT_ID_HELP),
    reason: str = typer.Option("manual", "--reason", "-r", help="Snapshot reason label"),
) -> None:
    """Snapshot the project's skill tree (tar.gz under .curator_backups/)."""
    from scigent.skills import curator_backup

    _resolve_project_or_exit(project_id)
    snap = curator_backup.snapshot_skills(config=ScigentConfig.from_env(), project_id=project_id, reason=reason)
    if snap:
        console.print(f"[green]snapshot created[/green]: {snap.name}")
    else:
        console.print("[yellow]snapshot skipped (backups disabled or no skills dir).[/yellow]")


@curator_app.command("rollback")
def curator_rollback(
    backup_id: str = typer.Argument(None, metavar="[BACKUP_ID]", help="Snapshot id (default: newest)"),
    project_id: str = typer.Option("default", "--project-id", "-p", help=_PROJECT_ID_HELP),
) -> None:
    """Restore the project's skill tree from a snapshot (safety-snapshots first; itself undoable)."""
    from scigent.skills import curator_backup

    _resolve_project_or_exit(project_id)
    ok, msg, _ = curator_backup.rollback(config=ScigentConfig.from_env(), project_id=project_id, backup_id=backup_id)
    if ok:
        console.print(f"[green]{msg}[/green]")
    else:
        console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)


@findings_app.command("search")
def findings_search(
    query: str = typer.Argument(..., help="Substring or entity keyword (drug, gene, cell line)"),
    limit: int = typer.Option(20, "--limit"),
) -> None:
    """Search the findings store by title / body / entity columns (current user only).

    "Current user" is the ``local`` row read from the DB (:func:`_local_user_id`), not
    ``get_profile().user_id_int`` — see that helper. The scope is never DROPPED on an unresolvable
    user: ``search_user_findings(user_id_int=None)`` searches EVERY user's findings, so this
    returns the empty result instead.
    """
    user_id_int = _local_user_id()
    rows = (
        get_state_db().search_user_findings(query, user_id_int=user_id_int, limit=limit)
        if user_id_int is not None
        else []
    )
    if not rows:
        console.print(f"[dim]no findings match {query!r}[/dim]")
        return
    table = Table(title=f"Findings · query={query!r}")
    for col in ["id", "title", "confidence", "drug", "gene", "cell_line", "created_at"]:
        table.add_column(col)
    for r in rows:
        table.add_row(
            str(r["id"]),
            (r["title"] or "")[:60],
            f"{r['confidence']:.2f}" if r["confidence"] is not None else "",
            r["entity_drug"] or "",
            r["entity_gene"] or "",
            r["entity_cell_line"] or "",
            r["created_at"],
        )
    console.print(table)


@findings_app.command("show")
def findings_show(finding_id: int = typer.Argument(...)) -> None:
    """Print the full body of one finding (current user only)."""
    # Scope by user_id: findings are a per-user lens (matches `findings search`), so a
    # finding id from another user is "not found" rather than readable. The id is the caller's
    # resolved `users` row (_local_user_id), not the profile's unresolved default of 1 — which,
    # if `local` landed elsewhere, made a STRANGER's findings readable by id and hid the caller's
    # own. An unresolvable `local` binds :uid to NULL, which `= :uid` matches nothing against, so
    # the fail-closed direction is "not found" rather than an unscoped read.
    user_id_int = _local_user_id()
    with get_state_db()._session() as session:  # noqa: SLF001
        row = (
            session.execute(
                _sa_text("SELECT * FROM user_findings WHERE id = :fid AND user_id = :uid"),
                {"fid": finding_id, "uid": user_id_int},
            )
            .mappings()
            .first()
        )
        match = dict(row) if row else None
    if not match:
        console.print(f"[red]finding {finding_id} not found[/red]")
        raise typer.Exit(code=1)
    console.print(f"[bold]{match['title']}[/bold]")
    console.print(f"[dim]id={match['id']} · session={match['session_id']} · confidence={match['confidence']}[/dim]")
    console.print(
        f"[dim]drug={match['entity_drug']} · gene={match['entity_gene']} · cell_line={match['entity_cell_line']}[/dim]"
    )
    console.print()
    console.print(match["body"])


@reasoning_app.command("explain")
def reasoning_explain(
    session: str = typer.Option(..., "--session"),
    turn: int = typer.Option(..., "--turn"),
) -> None:
    """Render a human-readable narrative of a session's reasoning at a turn."""
    text = explain_turn(session, turn)
    console.print(text)


@reasoning_app.command("traces")
def reasoning_traces(
    session: str = typer.Option(..., "--session"),
    turn: int | None = typer.Option(None, "--turn"),
) -> None:
    """List raw reasoning traces for a session (optionally filtered by turn)."""
    rows = list_traces(session, turn_id=turn)
    if not rows:
        console.print("[dim]no traces[/dim]")
        return
    table = Table(title=f"Reasoning traces · session={session}")
    for col in ["id", "turn", "type", "content"]:
        table.add_column(col)
    for r in rows:
        table.add_row(
            str(r["id"]),
            str(r["turn_id"]),
            r["capture_type"],
            (r["content"] or "")[:80],
        )
    console.print(table)


@campaign_app.command("list")
def campaign_list(limit: int = typer.Option(20, "--limit")) -> None:
    """List recent campaigns (current user only).

    Scoped to the ``local`` row read from the DB (:func:`_local_user_id`), not
    ``get_profile().user_id_int``. The guard is load-bearing rather than defensive:
    ``list_campaigns(user_id_int=None)`` drops the WHERE clause and lists every user's campaigns.
    """
    user_id_int = _local_user_id()
    rows = list_campaigns(user_id_int=user_id_int, limit=limit) if user_id_int is not None else []
    if not rows:
        console.print("[dim]no campaigns yet — call launch_campaign() from a chat to start one[/dim]")
        return
    table = Table(title="Campaigns")
    for col in ["id", "status", "iterations", "hypothesis", "started_at"]:
        table.add_column(col)
    for r in rows:
        table.add_row(
            r["id"][:8] + "…",
            r["status"],
            str(r["max_iterations"]),
            (r["hypothesis"] or "")[:60],
            r["started_at"],
        )
    console.print(table)


@campaign_app.command("status")
def campaign_status(campaign_id: str = typer.Argument(...)) -> None:
    """Show iteration-by-iteration status of a campaign."""
    snap = status_campaign(campaign_id)
    if not snap:
        console.print(f"[red]no campaign {campaign_id}[/red]")
        raise typer.Exit(code=1)
    console.print(f"[bold]{snap.hypothesis}[/bold]")
    console.print(
        f"  status={snap.status} · {snap.completed_iterations}/{snap.max_iterations} iters · "
        f"total ${snap.total_cost_usd:.4f}"
    )
    if snap.iterations:
        table = Table()
        for col in ["iter", "status", "cost", "summary"]:
            table.add_column(col)
        for it in snap.iterations:
            cost = f"${it['cost_usd']:.4f}" if it.get("cost_usd") is not None else ""
            table.add_row(
                str(it["iteration"]),
                it["status"],
                cost,
                (it.get("summary") or "")[:80],
            )
        console.print(table)
    if snap.result_summary:
        console.print()
        console.print("[bold]Aggregate summary[/bold]")
        console.print((snap.result_summary or "")[:2000])


@campaign_app.command("cancel")
def campaign_cancel(campaign_id: str = typer.Argument(...)) -> None:
    """Mark a campaign cancelled (synchronous MVP — no in-flight cascade yet)."""
    if cancel_campaign(campaign_id):
        console.print(f"[green]campaign {campaign_id} cancelled[/green]")
    else:
        console.print(f"[red]could not cancel {campaign_id} (not found or already terminal)[/red]")


def _project_cell(row: dict) -> str:
    """Render one ``list_projects`` row as ``label \\[identity]``, collapsed when the two are equal.

    Since the identity/label
    split a project carries a user-facing LABEL (``display_name``) and an immutable IDENTITY
    (``name``, an opaque 6-hex id for anything created after the split), and the identity is the
    handle you act on — the string ``--project-id`` takes and the segment its
    ``~/.scigent_v2/projects/<identity>/`` directory lives under. A listing that showed only
    "Oncology" would leave the reader with no way to reach either.

    Collapsed to the label alone when they are equal, which is every project that predates the
    split, the reserved ``default``, and any partition materialised through
    ``_get_or_create_project`` (``display_name`` NULL → the DB's ``COALESCE`` hands back the
    identity). Their label IS their identity, so printing it twice would add a bracket to every
    line of the common case and name nothing new.
    """
    label = row.get("display_name") or row.get("name") or ""
    identity = row.get("name") or ""
    if not identity or identity == label:
        return escape(str(label))
    return f"{escape(str(label))} \\[{escape(str(identity))}]"


@projects_app.command("list")
def projects_list() -> None:
    """List your projects — label, identity, and which one is the default.

    The discovery surface for ``--project-id`` (``scigent skills curator status -p <id>``,
    ``scigent skills curator pin -p <id>``): those options take a project's IDENTITY, and since the
    identity/label split that is an opaque id nothing else on the CLI prints. Read-only.

    The default project is the one carrying ``projects.is_default``, read through
    ``StateDB.default_project`` rather than by matching the string ``'default'`` — the contract
    SOFT-2819 established after name-matching broke every later project DELETE. Today the two agree
    (the label index forbids a second project labelled "default", and ``rename_project`` refuses
    the default outright), so this is choosing the stated identifier over one that merely happens
    to coincide.

    The listing's user comes from ``resolve_ids`` — the same read-only ``users`` lookup its sibling
    commands (``curator pin`` / ``unpin``) resolve their partition through — and NOT from
    ``get_profile()``. In a bare CLI process no ``ScigentAgent`` is ever constructed, so nothing
    resolves ``LocalProfile.user_id_int`` off its dataclass default of 1; on a shared Postgres the
    seed's ``ON CONFLICT DO NOTHING`` can skip and the freshly-minted ``local`` row land at another
    id (``scigent/gateway/runner.py`` documents the same hazard for ``recent_sessions``). The one
    surface that exists to discover ``--project-id`` values would then list someone else's projects.
    The project half of the resolution is discarded: only ``'local'`` is being resolved here (and
    an unresolvable ``local`` — a DB whose seed has not run — owns nothing, the same empty case as
    a user who has never taken a turn).
    """
    db = get_state_db()
    user_id_int, _ = resolve_ids("local", "default")
    rows = db.list_projects(user_id_int) if user_id_int is not None else []
    if not rows:
        # Not an error state: a partition row is minted at session init, so a user who has never
        # run a turn genuinely owns nothing yet.
        console.print("[dim]no projects yet — one is created on your first session[/dim]")
        return
    default = db.default_project(user_id_int)
    default_id = default["id"] if default else None
    table = Table(title="Projects")
    table.add_column("project")
    table.add_column("default", justify="center")
    for row in rows:
        table.add_row(_project_cell(row), "[green]✓[/green]" if row["id"] == default_id else "")
    console.print(table)
    console.print(
        "[dim]--project-id takes the identity: the value in \\[brackets], "
        "or the name itself on a row that shows only one.[/dim]"
    )


def _project_label_or_exit(label: str) -> str:
    """A project LABEL as the user typed it, validated, or exit 2.

    Whitespace-only is refused, and so is anything that is not a single path segment (``/``,
    ``\\``, ``.``, ``..``, an absolute path): a label renders as a folder heading, and projects
    that predate the identity/label split still use their human name AS their on-disk identity, so
    a path-shaped label stays refused as defence-in-depth (SOFT-2993).
    """
    import pathlib

    label = label.strip()
    if not label:
        console.print("[red]a project name must not be empty[/red]")
        raise typer.Exit(code=2)
    if label in {".", ".."} or "/" in label or "\\" in label or pathlib.PurePath(label).is_absolute():
        console.print("[red]a project name must be a single path segment (no '/', '\\', '.' or '..')[/red]")
        raise typer.Exit(code=2)
    return label


def _projects_user_or_exit() -> int:
    """The ``local`` user's row id for a project write, or exit 1 when it has no row yet.

    Read-only (``resolve_ids``): a CLI command never mints a ``users`` row — session init is the
    one legitimate creation path — so a user who has never run a session is told to start one."""
    user_id_int = _local_user_id()
    if user_id_int is None:
        console.print("[red]no local user yet[/red] — start a session first (open one in the desktop app)")
        raise typer.Exit(code=1)
    return user_id_int


def _owned_project_or_exit(user_id_int: int, project: str) -> dict:
    """Resolve an IDENTITY or a LABEL to the caller's project row, or exit 1 (identity wins, the
    same resolver ``_get_or_create_project`` applies to a profile's project string)."""
    db = get_state_db()
    name = project.strip()
    project_id_int = db._project_id_by_identity_or_label(user_id_int, name) if name else None  # noqa: SLF001
    row = db.get_project(project_id_int, user_id_int) if project_id_int is not None else None
    if row is None:
        console.print(f"[red]no such project '{escape(name)}'[/red] — see [bold]scigent projects list[/bold]")
        raise typer.Exit(code=1)
    return row


@projects_app.command("create")
def projects_create(label: str = typer.Argument(..., help="The new project's name (its label)")) -> None:
    """Create a project. Its identity is minted for you; the name you give is its label."""
    from scigent.state.db import ProjectNameConflictError

    label = _project_label_or_exit(label)
    user_id_int = _projects_user_or_exit()
    try:
        row = get_state_db().create_project(user_id_int, label)
    except ProjectNameConflictError:
        console.print(f"[red]you already have a project called '{escape(label)}'[/red]")
        raise typer.Exit(code=1) from None
    console.print(f"created project {_project_cell(row)}")


@projects_app.command("rename")
def projects_rename(
    project: str = typer.Argument(..., help="The project's identity or current label"),
    new_label: str = typer.Argument(..., help="The new label"),
) -> None:
    """Relabel a project. Only the label changes; its identity (and directory) never moves.

    A pure label write, so it needs no quiescence: nothing a running agent holds derives from the
    label. The default project cannot be renamed (SOFT-2819)."""
    from scigent.state.db import DefaultProjectRenameError, ProjectNameConflictError

    new_label = _project_label_or_exit(new_label)
    user_id_int = _projects_user_or_exit()
    row = _owned_project_or_exit(user_id_int, project)
    try:
        renamed = get_state_db().rename_project(row["id"], user_id_int, new_label)
    except ProjectNameConflictError:
        console.print(f"[red]you already have a project called '{escape(new_label)}'[/red]")
        raise typer.Exit(code=1) from None
    except DefaultProjectRenameError:
        console.print("[red]the default project cannot be renamed[/red]")
        raise typer.Exit(code=1) from None
    if renamed is None:
        console.print(f"[red]no such project '{escape(project)}'[/red]")
        raise typer.Exit(code=1)
    console.print(f"renamed to {_project_cell(renamed)}")


@projects_app.command("delete")
def projects_delete(project: str = typer.Argument(..., help="The project's identity or label")) -> None:
    """Delete a project. Its sessions, memory and findings move to your default project first.

    The default project cannot be deleted. Run this while the desktop app is closed: a session the
    app holds open keeps its old partition until the app restarts (this process cannot reach it)."""
    from scigent.state.db import DefaultProjectDeletionError

    user_id_int = _projects_user_or_exit()
    row = _owned_project_or_exit(user_id_int, project)
    db = get_state_db()
    default = db.default_project(user_id_int)
    if default is not None and default["id"] == row["id"]:
        console.print("[red]the default project cannot be deleted[/red]")
        raise typer.Exit(code=1)
    try:
        deleted = db.delete_project(row["id"], user_id_int)
    except DefaultProjectDeletionError:
        console.print("[red]the default project cannot be deleted[/red]")
        raise typer.Exit(code=1) from None
    if not deleted:
        console.print(f"[red]no such project '{escape(project)}'[/red]")
        raise typer.Exit(code=1)
    console.print(f"deleted project {_project_cell(row)}; its contents moved to the default project")


@app.command()
def sessions() -> None:
    """List the live sessions and the tool each is running right now (obs4, SOFT-1709).

    Reads ``gateway.live_activity()`` — one row per live session, keyed by session id, with the
    persona, run status, and the tool it's executing this instant (or a dim dash when it's thinking
    between tools). Reads this process's LRU cache (usually empty unless a turn is in flight —
    ps7-d retired the cross-process daemon fleet view).
    """
    from scigent.gateway.runner import ScigentGateway

    gateway = ScigentGateway(config=ScigentConfig.from_env())
    try:
        # Best-effort read (SOFT-1709 review nit): a DB error should surface as a dim line,
        # not a traceback + non-zero exit. The return still hits the outer finally.
        try:
            rows = gateway.live_activity()
        except Exception as exc:  # noqa: BLE001
            console.print(f"[dim]couldn't read fleet: {exc}[/dim]")
            return
        if not rows:
            console.print("[dim]no live sessions[/dim]")
            return
        table = Table(title="Live sessions")
        for col in ["session_id", "persona", "status", "current_span"]:
            table.add_column(col)
        for r in rows:
            span = r["current_span"]
            table.add_row(
                r["session_id"],
                r["persona"],
                r["status"],
                span if span is not None else "[dim]—[/dim]",
            )
        console.print(table)
    finally:
        # Constructing an in-process ScigentGateway starts a JobSupervisor thread + event-bus
        # subscribers; shutdown(None) tears them down (a no-op session close on the daemon client).
        gateway.shutdown(None)


@app.command()
def info() -> None:
    """Print SCIGENT v2 environment info."""
    cfg = ScigentConfig.from_env()
    console.print("[bold]SCIGENT v2[/bold]")
    console.print(f"  home: {cfg.scigent_home}")
    console.print(f"  database_url: {cfg.database_url}")
    console.print(f"  reference_cards_dir: {cfg.reference_cards_dir}")
    console.print(f"  env_file: {cfg.scigent_home / '.env'}")
    from scigent.profile.role import resolve_role_with_source

    _role, _source = resolve_role_with_source(cfg)
    console.print(f"  role: {_role} (source: {_source})")
    console.print()
    console.print("[bold]Model role table[/bold]")
    try:
        from scigent.model.router import ModelRouter

        router = ModelRouter(config=cfg)
        for role, (provider, model) in router._role_table.items():
            console.print(f"  {role:>10} → {provider}/{model}")
    except Exception as exc:  # noqa: BLE001
        console.print(f"  [red]router unavailable: {exc}[/red]")


@app.command()
def init(
    non_interactive: bool = typer.Option(
        False, "--non-interactive", "-y", help="Don't prompt — accept existing values"
    ),
    postgres: bool | None = typer.Option(
        None,
        "--postgres/--no-postgres",
        help="Bootstrap a local Postgres cluster. In --non-interactive mode this is required to "
        "opt in (default: skip); in interactive mode it skips the yes/no prompt when given.",
    ),
    env: str | None = typer.Option(
        None,
        "--env",
        help="Wire this machine to the org config store /scigent/{local,dev,prod} (SOFT-2190). "
        "Persists only the env selector; shared config + API-key secrets load from AWS SSM at "
        "runtime — no secret is written to disk. Omit for the classic key-by-key setup.",
    ),
) -> None:
    """Credential setup + optional local Postgres. Writes ~/.scigent_v2/.env.

    Without --env: the classic interactive flow (Anthropic/OpenAI keys).
    With --env {local|dev|prod}: wire the org SSM config store instead of entering keys.
    """
    if env is not None and env not in ("local", "dev", "prod"):
        raise typer.BadParameter("--env must be one of: local, dev, prod")
    code = init_interactive(non_interactive=non_interactive, postgres=postgres, env=env)
    raise typer.Exit(code=code)


@app.command()
def doctor(
    ping: bool = typer.Option(False, "--ping", help="Also issue live test calls to Anthropic / OpenAI"),
) -> None:
    """Health check: Python, deps, state DB, registries, credentials."""
    code = run_doctor(ping_providers=ping)
    raise typer.Exit(code=code)


@role_app.command("show")
def role_show() -> None:
    """Print the resolved install role and where it came from (env | marker | default)."""
    from scigent.profile.role import resolve_role_with_source

    role, source = resolve_role_with_source(ScigentConfig.from_env())
    console.print(f"role: [bold]{role}[/bold] (source: {source})")


@role_app.command("set")
def role_set(role: str = typer.Argument(..., metavar="ROLE", help="user")) -> None:
    """Persist the install role to the ~/.scigent_v2/role marker.

    Only ``user`` is accepted. A second role (``developer``) existed until SOFT-2372 step 2 and was
    removed because the worker could grant it to itself; passing it exits non-zero and writes nothing.
    """
    from scigent.profile.role import write_role_marker

    cfg = ScigentConfig.from_env()
    try:
        marker = write_role_marker(cfg, role)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    console.print(f"role set to [bold]{role}[/bold] → {marker}")
    if os.environ.get(cfg.scigent_role_env):
        console.print(f"[yellow]note: ${cfg.scigent_role_env} is set and takes precedence over the marker[/yellow]")


@role_app.command("clear")
def role_clear() -> None:
    """Delete the role marker → back to the default (user)."""
    marker = ScigentConfig.from_env().role_marker_path
    if marker.exists():
        marker.unlink()
        console.print(f"cleared role marker {marker} → default (user)")
    else:
        console.print("no role marker set → already default (user)")


@livetest_app.command("run")
def livetest_run(
    suite_path: str | None = typer.Argument(
        None, metavar="[SUITE_PATH]", help="YAML suite file (omit to use --prompt)"
    ),
    prompt: list[str] = typer.Option(
        None, "--prompt", "-p", help="Ad-hoc prompt (repeatable); mutually exclusive with SUITE_PATH"
    ),
    mode: str | None = typer.Option(
        None,
        "--mode",
        help=(
            "chat | gateway (every case on one session) | ask (a fresh session per case). All modes "
            "run in-process with no terminal. Overrides a suite file's own mode when given."
        ),
    ),
    out: Path = typer.Option(Path("livetest/reports"), "--out", help="Report root; a timestamped subdir is created"),
    persona: str | None = typer.Option(
        None, "--persona", help="Run the suite AS this persona (overrides a suite file's own persona)"
    ),
) -> None:
    """Drive real SCIGENT over a suite (or ad-hoc prompts) and write a captured report.

    Live, nondeterministic, and credential-dependent — invoked manually or by the
    ``scigent_livetest`` skill, never in the pytest suite.
    """
    from datetime import datetime

    from pydantic import ValidationError

    from scigent.livetest.report import attribution_warnings, render_report
    from scigent.livetest.runner import CaseResult, run_suite
    from scigent.livetest.suite import SUITE_MODES, load_suite, suite_from_prompts

    if suite_path and prompt:
        console.print("[red]give a SUITE_PATH or --prompt(s), not both[/red]")
        raise typer.Exit(code=2)
    # The accepted set is DERIVED from Suite.mode's Literal (SOFT-2724) — a second hardcoded list
    # here would drift silently the moment a mode is added to one and not the other.
    if mode is not None and mode not in SUITE_MODES:
        legal = ", ".join(repr(m) for m in SUITE_MODES)
        console.print(f"[red]--mode must be one of {legal}, got {mode!r}[/red]")
        raise typer.Exit(code=2)
    if suite_path:
        try:
            suite = load_suite(suite_path)
        except (ValidationError, ValueError) as exc:
            console.print(f"[red]invalid suite {suite_path}: {exc}[/red]")
            raise typer.Exit(code=2) from exc
        if mode is not None:
            suite = suite.model_copy(update={"mode": mode})
    elif prompt:
        suite = suite_from_prompts(list(prompt), mode=mode or "chat")
    else:
        console.print("[red]nothing to run: pass a SUITE_PATH or at least one --prompt[/red]")
        raise typer.Exit(code=2)

    # Effective persona: CLI --persona overrides the suite file's own persona (SOFT-1919). Validate
    # + stamp it onto the suite so the report header/driver both see the persona actually run.
    eff_persona = _persona_or_exit(persona if persona is not None else suite.persona)
    if eff_persona != suite.persona:
        suite = suite.model_copy(update={"persona": eff_persona})

    # AC3 (SOFT-2724): refuse BEFORE any case runs when the credentials this suite needs cannot
    # resolve, naming SCIGENT_HOME as the cause — isolating the home is what silently removes them.
    # Every mode runs in THIS process, so every mode resolves credentials here.
    from scigent.livetest.preflight import PreflightError, check_credentials, livetest_state

    cfg = ScigentConfig.from_env()
    try:
        check_credentials(suite, config=cfg)
    except PreflightError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc

    try:
        with livetest_state(config=cfg) as (reader_db, schema_name, lease_guard):
            results = run_suite(
                suite,
                workdir=Path.cwd(),
                persona=eff_persona,
                state_db=reader_db,
                lease_guard=lease_guard,
            )
            try:
                lease_guard()
            except Exception as exc:  # noqa: BLE001 - preserve report, but mark it technically failed
                failure = f"{type(exc).__name__}: {exc}"
                if results:
                    results[-1].error = results[-1].error or failure
                    results[-1].raw_output += f"\nLEASE FAILED BEFORE REPORT: {failure}\n"
                else:
                    results.append(
                        CaseResult(
                            case_id="lease",
                            prompt="",
                            raw_output=f"LEASE FAILED BEFORE REPORT: {failure}\n",
                            latency_s=0.0,
                            error=failure,
                        )
                    )
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            out_dir = render_report(suite, results, db=reader_db, out_dir=out / stamp)
            (out_dir / "schema.txt").write_text(
                f"schema={schema_name}\nretention=until-slot-reuse\n",
                encoding="utf-8",
            )

            # The reader is the same object the in-process gateway writer received.
            for warning in attribution_warnings(reader_db, results):
                console.print(f"[yellow]⚠ attribution:[/yellow] {warning}")
    except PreflightError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc

    console.print(f"[green]report:[/green] {out_dir / 'report.md'}")
    console.print(f"[green]schema:[/green] {schema_name} [dim](retention=until-slot-reuse)[/dim]")
    for r in results:
        flag = " [yellow](timeout)[/yellow]" if r.timed_out else ""
        if r.error:
            flag += f" [red](FAILED: {r.error})[/red]"
        console.print(f"  {r.case_id}: {r.latency_s:.1f}s{flag}")

    # A turn that RAISED is a harness-level failure, not a judgement about SCIGENT's answer — the one
    # thing this command may legitimately decide for itself. Exiting 0 would launder a crash into an
    # ordinary-looking report; the report is still written first, so the evidence survives either way.
    failed = [r.case_id for r in results if r.error]
    if failed:
        console.print(f"[red]{len(failed)} case(s) failed technically: {', '.join(failed)}[/red]")
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
