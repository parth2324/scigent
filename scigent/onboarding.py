"""Onboarding — ``scigent init`` interactive setup + ``scigent doctor`` health check.

Today this writes credentials to ``~/.scigent_v2/.env`` (chmod 600) which is auto-
loaded on every CLI invocation. When the sqlcipher vault lands (Plan 01 Task
1.8), this module switches over with no caller change — the public surface is
``init_interactive()`` and ``run_doctor()``.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import os
import platform
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table

from scigent.config import RETIRED_DATADOG_ENV_PREFIXES as _RETIRED_DATADOG_ENV_PREFIXES
from scigent.config import ROLE_PROVIDERS_ENV, ScigentConfig, parse_role_providers
from scigent.worktree import DEFAULT_HOME_DIRNAME

console = Console()

# SOFT-2399. This module had no logger by design — it is user-facing and reports through
# `console` / doctor rows. But `apply_env_file_to_environ` runs at IMPORT time inside
# `maybe_autoload_env`'s blanket `except: pass`, so `console.print` there would inject text
# into a starting Rich TUI and an exception would be swallowed. A WARNING reaches
# `logging.lastResort` (one stderr line, since the root logger stays at WARNING) — the same
# mechanism `scigent/agents/registry.py` uses for its own refusals.
#
# An earlier version of this comment claimed "`scigent doctor` reports the same condition durably".
# That was false when written — nothing surfaced a denylisted key, so this WARNING was the only
# signal, emitted at package import before the Rich banner and lost whenever stderr is a log file
# or the TUI redraws. `_check_env_file` now reports it, and `write_env_file` drops denylisted keys
# so `scigent init` stops silently re-persisting one.
logger = logging.getLogger(__name__)


class CheckResult(BaseModel):
    name: str
    ok: bool
    detail: str = ""

    @property
    def icon(self) -> str:
        return "[green]✓[/green]" if self.ok else "[red]✗[/red]"


# ---------- .env file management ----------

ENV_FILE_NAME = ".env"

# Keys an env FILE may never set — only a real process environment may (SOFT-2399).
#
# An env file is not a trusted authority. Both merge paths below take whatever is on disk:
# ``_autoload_nearest_env`` uses the first ``.env`` walking CWD -> root, and
# ``apply_env_file_to_environ`` reads ``<scigent_home>/.env`` and ASSIGNS over a blank shell
# value. Meanwhile ``run_python`` bypasses ``WritePolicy`` entirely
# (``scigent/bio_tools/code/sandbox.py``), so an agent can write either file. A *capability*
# flag merged from there would let a persona grant itself authority for the next process —
# exactly the class of hole ``SCIGENT_ENABLE_AUTHORED_PERSONAS`` exists to close.
#
# The same holds for *redirection* keys (CF-2, SYSTEMS_REVIEW 2.12): a planted file must not pick
# the executable the worker runs (``SCIGENT_CLAUDE_CLI_PATH``), the endpoint every API key is
# sent to (any ``*_BASE_URL``), the database the core writes to (``SCIGENT_DATABASE_URL``,
# ``DATABASE_URL``, ``SCIGENT_DB_SECRET_ARN``), the launcher-ownership marker, or the interpreter
# every child Python process boots (``PYTHONHOME`` / ``PYTHONPATH`` / ``PYTHONSTARTUP``). On the
# desktop app ``SCIGENT_DATABASE_URL`` is scrubbed by the launcher but never set, so without this a
# ``<SCIGENT_HOME>/.env`` would re-inject it under ``apply_env_file_to_environ``.
#
# Ordinary configuration (``SCIGENT_HOME``, DB host/port/name/user/password, API keys) is
# deliberately NOT here: that is what ``<SCIGENT_HOME>/.env`` is for. A WALKED-UP ``.env`` is
# stricter (:data:`WALKUP_ENV_DENYLIST`, :data:`WALKUP_ENV_HOME_SCOPED`), because DB routing and
# the home location do redirect where secrets go.
#
# ``ScigentConfig.authored_personas_enabled`` documents that its strict raise-on-unknown parse
# is safe ONLY because of this denylist — without it a planted junk value would be a denial
# of service. Both loaders and the persist filter go through :func:`env_file_key_denied`, which
# also applies :data:`ENV_FILE_DENIED_SUFFIXES`.
LAUNCHER_OWNED_ENV = "SCIGENT_LAUNCHER_OWNED"
"""Set (non-empty) by the desktop launcher's ``child_env``. When present, ``maybe_autoload_env``
skips the CWD walk-up: the launcher owns the environment and only ``<SCIGENT_HOME>/.env`` (under
the denylist) may fill gaps. The launcher spells this name as a string literal because it must not
import ``scigent`` before ``enter_core_env``; ``test_launcher_env_ownership.py`` pins the two."""

ENV_FILE_DENYLIST = frozenset(
    {
        "SCIGENT_ENABLE_AUTHORED_PERSONAS",
        "SCIGENT_CLAUDE_CLI_PATH",
        "SCIGENT_DATABASE_URL",
        "DATABASE_URL",
        "SCIGENT_DB_SECRET_ARN",
        LAUNCHER_OWNED_ENV,
        "PYTHONHOME",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        # Proxy and CA-trust variables are a ``*_BASE_URL`` by another name: a proxy plus a trusted
        # attacker CA intercepts every API key / OAuth token. ``worker_env`` forwards exactly these
        # to the claude_code CLI worker, so only a real process environment may set them.
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "NODE_EXTRA_CA_CERTS",
        "NODE_OPTIONS",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
    }
)
ENV_FILE_DENIED_SUFFIXES = ("_BASE_URL",)  # ANTHROPIC_BASE_URL, OPENAI_BASE_URL, SCIGENT_*_BASE_URL, ...

# Keys a WALKED-UP (CWD -> root) ``.env`` may not set, on top of :data:`ENV_FILE_DENYLIST`. The
# walk-up runs before ``<SCIGENT_HOME>/.env`` under setdefault, so a CWD file naming the DB host
# would send the home file's real password to it. Only ``<SCIGENT_HOME>/.env`` (outside any
# workdir) may route the database; ``scigent worktree init`` writes these into the worktree's
# private home for exactly that reason.
#
# ``SCIGENT_ROLE_PROVIDERS`` is here too: it is what makes a metered model-API key live (owner decision
# 2026-12-24, opt-in API keys), so a planted CWD file must not switch a role onto a metered provider.
# The key of an opted-in provider is likewise taken only from ``<SCIGENT_HOME>/.env`` or the shell —
# see :func:`_drop_walked_up_opted_model_keys` (a key for a provider NOT opted in is inert either way).
WALKUP_ENV_DENYLIST = frozenset({"SCIGENT_DB_HOST", "SCIGENT_DB_PORT", "SCIGENT_DB_USER", ROLE_PROVIDERS_ENV})
# Keys a walked-up ``.env`` may set ONLY to a path inside the default home or the per-worktree
# homes root. ``SCIGENT_HOME`` chooses which ``.env`` is trusted to route the DB, so an arbitrary
# value would launder a planted file into the trusted slot; the vault is where notes are written.
WALKUP_ENV_HOME_SCOPED = frozenset({"SCIGENT_HOME", "SCIGENT_VAULT"})


def _normalize_env_key(key: str) -> str:
    """Canonical spelling of an env-file key: ``export`` prefix dropped, stripped, upper-cased.

    Upper-cased because Windows ``os.environ`` is case-insensitive (``anthropic_base_url`` IS
    ``ANTHROPIC_BASE_URL``) and POSIX tools honour lowercase proxy variables.
    """
    k = key.strip()
    if k[:6].lower() == "export" and k[6:7].isspace():
        k = k[7:]
    return k.strip().upper()


def env_file_key_denied(key: str) -> bool:
    """True when an env FILE may not set ``key`` (only a real process environment may).

    Case-insensitive: see :func:`_normalize_env_key`.
    """
    k = _normalize_env_key(key)
    return k in ENV_FILE_DENYLIST or k.endswith(ENV_FILE_DENIED_SUFFIXES)


def _trusted_home_roots() -> tuple[Path, ...]:
    from scigent.worktree import default_homes_root

    return (Path.home() / DEFAULT_HOME_DIRNAME, default_homes_root())


def _path_within(value: str, roots: tuple[Path, ...]) -> bool:
    try:
        target = os.path.normcase(str(Path(value).expanduser().resolve()))
    except (OSError, RuntimeError, ValueError):
        return False
    for root in roots:
        base = os.path.normcase(str(root.expanduser().resolve()))
        if target == base or target.startswith(base.rstrip("\\/") + os.sep):
            return True
    return False


def walkup_env_key_denied(key: str, value: str) -> bool:
    """True when a WALKED-UP ``.env`` may not set ``key`` to ``value``.

    Superset of :func:`env_file_key_denied`: also refuses DB routing keys
    (:data:`WALKUP_ENV_DENYLIST`) and home/vault paths outside the trusted home roots
    (:data:`WALKUP_ENV_HOME_SCOPED`).
    """
    if env_file_key_denied(key):
        return True
    k = _normalize_env_key(key)
    if k in WALKUP_ENV_DENYLIST:
        return True
    if k in WALKUP_ENV_HOME_SCOPED:
        return not _path_within(value.strip().strip("'\""), _trusted_home_roots())
    return False


ENV_HEADER = (
    "# SCIGENT v2 environment file. Auto-loaded on every `scigent` invocation.\n"
    "# Generated by `scigent init`. You can edit this by hand; rerun `scigent init` to refresh.\n"
)


def env_file_path(config: ScigentConfig | None = None) -> Path:
    cfg = config or ScigentConfig.from_env()
    return cfg.scigent_home / ENV_FILE_NAME


def _memory_drop_locations() -> str:
    """Human-readable note for ``scigent init``: the L4/L5 personal + project memory surfaces.

    Both are DB-canonical (no file): L4 personal context is learned as you work, and L5 is the
    project's memory facts, the highest-standing of which load into the system prompt. See
    ``scigent.memory.snapshot``.
    """
    return (
        "Personal context (L4): your preferences are learned automatically as you work.\n"
        "Project memory (L5): facts the agent records as you work; pinned and often-reinforced "
        "ones load into every session."
    )


def load_env_file(config: ScigentConfig | None = None) -> dict[str, str]:
    """Read the env file as a dict; missing keys return ``{}``."""
    path = env_file_path(config)
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip().strip("'\"")
    return out


def write_env_file(values: dict[str, str], *, config: ScigentConfig | None = None) -> Path:
    """Write env file atomically with mode 0600."""
    cfg = config or ScigentConfig.from_env()
    cfg.ensure_home()
    path = env_file_path(cfg)
    tmp = path.with_suffix(".env.tmp")
    lines = [ENV_HEADER, ""]
    dropped: list[str] = []
    for k, v in sorted(values.items()):
        # SOFT-2399: never PERSIST a key an env file may not set. `scigent init` and
        # `scigent vault enable` round-trip this file through load_env_file -> write_env_file, so
        # without this a denylisted key an operator added by hand survives every rewrite while
        # being ignored on every read — the worst of both, and it looks like the flag is broken.
        if env_file_key_denied(k):
            logger.warning(
                "dropping %r while writing %s — this key is accepted only from a real process "
                "environment (SOFT-2399), so persisting it here would be misleading.",
                k,
                path,
            )
            dropped.append(k)
            continue
        if v:
            # Quote values that contain whitespace or special chars
            quoted = v if v.replace("/", "").replace(":", "").replace(".", "").replace("-", "").isalnum() else f'"{v}"'
            lines.append(f"{k}={quoted}")
    # Owner-only from creation (no world-readable window before a chmod), then the one shared
    # owner-only helper, which also sets the Windows ACL that chmod cannot.
    from scigent.worktree import restrict_to_owner

    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    restrict_to_owner(tmp)
    tmp.replace(path)
    if dropped:
        # The log line above reaches nobody on a default install; say it once, where the user is.
        print(
            f"note: {path} no longer keeps {', '.join(dropped)} — env files may not set these. "
            "Export them in your shell instead.",
            file=sys.stderr,
        )
    return path


def apply_env_file_to_environ(config: ScigentConfig | None = None) -> None:
    """Merge env-file values into ``os.environ`` — an EXPLICIT non-empty shell
    value still wins, but a blank shell value (``SCIGENT_DB_PASSWORD=""``) is
    treated as "unset" and the .env value fills in.

    Motivating incident: an upstream shell / harness exports
    ``SCIGENT_DB_PASSWORD=""`` (e.g. leftover from a dev-flip clear, or a wrapper
    that scrubs a template variable). Plain ``setdefault`` then skips the .env
    value because the key exists; ``ScigentConfig.db_password`` strips the empty
    string to ``None``; ``resolve_db_password`` falls through to AWS Secrets
    Manager for the env-defaulted ARN and returns the *dev-RDS* password,
    which is then sent to whatever ``SCIGENT_DB_HOST`` resolves to (usually
    localhost) and is rejected. The user sees "password authentication failed"
    against a local PG that would have accepted the .env password.

    Semantic: a shell value is "present" only if it contains at least one
    non-whitespace character. Anything else is treated as absent so .env can
    override. If a caller deliberately wants an empty password (e.g. to force
    SM lookup), they can just leave SCIGENT_DB_PASSWORD out of .env entirely.
    """
    for k, v in load_env_file(config).items():
        # SOFT-2399: a capability flag must not be settable by a file inside the agent's
        # write reach. `continue`, never `break` — a denied key must not stop the rest of
        # the file from loading, or listing it above the DB password would silently break
        # every credential below it.
        if env_file_key_denied(k):
            logger.warning(
                "ignoring %r from the env file %s — this key is accepted only from a real "
                "process environment (SOFT-2399). Export it in your shell instead.",
                k,
                env_file_path(config),
            )
            continue
        if not os.environ.get(k, "").strip():
            os.environ[k] = v


# ---------- model provider check ----------


def worker_provider_problem(cfg: ScigentConfig) -> tuple[str, str | None]:
    """Ask the configured worker provider, through the provider contract, whether it can serve.

    Returns ``(provider_name, problem)`` where ``problem`` is ``None`` when the provider is usable.
    Model-free and network-free: the provider registry builds the provider and its optional
    ``check_auth()`` hook (``None`` when ready, else a one-line reason) inspects local credentials
    only. A provider without the hook is assumed ready — it authenticates itself at its first send.
    No metered call is ever made (X1: subscription only).
    """
    from scigent.model.providers.registry import configured_worker_provider, create_provider, role_refusal

    name = configured_worker_provider(cfg)
    try:
        provider = create_provider(name, cfg)
    except Exception as exc:  # noqa: BLE001 — unknown name or a provider that cannot be built
        return name, f"{type(exc).__name__}: {exc}"
    # A text-only (opt-in API) provider can never be the worker: report that, never ask for its key.
    refusal = role_refusal("worker", provider)
    if refusal is not None:
        return name, refusal
    check_auth = getattr(provider, "check_auth", None)
    if not callable(check_auth):
        return name, None
    try:
        problem = check_auth()
    except Exception as exc:  # noqa: BLE001 — a broken hook is a problem, never a crash
        return name, f"auth check failed: {type(exc).__name__}: {exc}"
    return name, (str(problem) if problem else None)


# ---------- interactive init ----------


def _bootstrap_local_interactive(cfg: ScigentConfig, *, non_interactive: bool) -> str | None:
    """Bootstrap the local Postgres cluster with the interactive docker-daemon retry.

    Returns the bootstrapped password (→ localhost backend) or ``None`` if it was
    skipped/failed. Shared by :func:`_run_postgres_section` (classic init) and
    :func:`_init_env_mode` (``scigent init --env local``).

    If docker's there but the daemon isn't running we ask the dev to start Docker Desktop
    and retry — the most common "compose up failed" cause on Macs and mechanical to fix.
    Interactive-only: an unattended ``scigent init`` in CI shouldn't wait on human input, and
    we deliberately DON'T auto-launch Docker (spawning a GUI app implicitly isn't expected).
    """
    result = bootstrap_local(cfg, non_interactive=non_interactive)
    if not non_interactive and result.reason == "docker_daemon_stopped":
        console.print("  [yellow]Docker daemon isn't running.[/yellow]")
        if Confirm.ask("  Start Docker Desktop, then press y to retry (n to skip)", default=True):
            result = bootstrap_local(cfg, non_interactive=non_interactive)
    if result.skipped:
        console.print(f"  [yellow]skipped:[/yellow] {result.detail}")
        return None
    if result.ok:
        console.print(f"  [green]✓[/green] Postgres ready: {result.detail}")
        # For compose the "data dir" is really the compose file; the native path points at
        # the pgdata directory. Label accordingly so the message stays truthful.
        label = "compose" if result.data_dir.suffix in (".yml", ".yaml") else "data dir"
        console.print(f"  {label}: [cyan]{result.data_dir}[/cyan]")
        # SCIGENT is Postgres-only (SOFT-1847): a successful local bootstrap always becomes the
        # backend — `_apply_pg_env` writes host+port whenever a password is present.
        return result.password
    console.print(f"  [red]✗ {result.detail}[/red]")
    return None


def _run_postgres_section(
    cfg: ScigentConfig, *, non_interactive: bool, postgres: bool | None
) -> tuple[str | None, bool]:
    """Classic ``scigent init`` Postgres-backend picker (local / dev-RDS / skip).

    Returns ``(pg_password, pg_dev)``. The org-config-store flow uses only the local
    branch (via :func:`_bootstrap_local_interactive`), never the dev-RDS branch — dev/prod
    DB config comes from the store — so it calls that helper directly rather than this picker.
    """
    console.print("\n[bold]3. Postgres backend[/bold]")
    # Three-way choice: bootstrap a local cluster, point at Tahoe's dev RDS, or skip.
    # Non-interactive collapses to the two-way flag (dev requires the interactive picker
    # — an unattended `scigent init` on someone's machine should never silently repoint at
    # a shared cluster).
    if non_interactive:
        choice = "local" if postgres else "skip"
    else:
        console.print(
            "  [cyan]local[/cyan] — bootstrap a dev cluster on this machine\n"
            "  [cyan]dev[/cyan]   — connect to Tahoe's dev RDS (password from AWS Secrets Manager)\n"
            "  [cyan]skip[/cyan]  — leave the current config alone"
        )
        # Preserve --postgres/--no-postgres in interactive mode too by folding into the default.
        default_choice = "local" if postgres or postgres is None else "skip"
        choice = Prompt.ask(
            "  Where should scigent connect to Postgres?",
            choices=["local", "dev", "skip"],
            default=default_choice,
        )

    pg_password: str | None = None
    pg_dev = False
    if choice == "local":
        pg_password = _bootstrap_local_interactive(cfg, non_interactive=non_interactive)
    elif choice == "dev":
        pg_dev = True
        console.print(f"  [green]✓[/green] scigent will connect to dev RDS: [cyan]{DEV_PG_HOST}[/cyan]")
        console.print(
            "  password: resolved at connect time from SCIGENT_DB_SECRET_ARN, served by the\n"
            "  /scigent/dev org config store (SOFT-2190; needs AWS creds). This machine is opted\n"
            "  into that store — equivalent to `scigent init --env dev` for DB config."
        )
    else:
        console.print("  [dim]skipped[/dim]")
    return pg_password, pg_dev


# DB connection keys the org config store owns for dev/prod (host/port/name + the RDS secret
# ARN + password). Dropped from a `scigent init --env dev|prod` write so stale local-init leftovers
# can't shadow the store at hydration. ``local`` keeps its bootstrapped SCIGENT_DB_PASSWORD/localhost.
_STORE_DB_KEYS = (
    "SCIGENT_DB_HOST",
    "SCIGENT_DB_PORT",
    "SCIGENT_DB_NAME",
    "SCIGENT_DB_PASSWORD",
    "SCIGENT_DB_SECRET_ARN",
)


def _init_env_mode(
    cfg: ScigentConfig,
    existing: dict[str, str],
    *,
    env: str,
    non_interactive: bool,
    postgres: bool | None,
) -> int:
    """``scigent init --env {local|dev|prod}`` — wire this machine to the org config store (SOFT-2190).

    Persists only the env selector (``SCIGENT_CONFIG_SSM_ENV`` + ``SCIGENT_ENV``). The shared
    config and the API-key secrets are fetched from SSM ``/scigent/<env>`` at runtime by
    :func:`maybe_autoload_env` — so nothing secret is written to disk and no secret is
    dereferenced here. Stale plaintext copies of the org-store keys from a pre-SSM
    ``scigent init`` are removed so they can't shadow (win over) the store at autoload.

    Postgres: for ``local`` a local cluster is still bootstrapped (its ``SCIGENT_DB_PASSWORD``
    is a per-machine value, not in the store). For ``dev``/``prod`` the DB connection
    (host/port/name + ``SCIGENT_DB_SECRET_ARN``) is served by the store and left untouched here.
    """
    from scigent.credentials.org_config import POINTER_KEYS, opted_in_model_api_keys, retired_model_api_keys

    console.print(
        Panel.fit(
            f"[bold]SCIGENT v2 Onboarding — org config store[/bold]\n\n"
            f"Wiring this machine to the [cyan]/scigent/{env}[/cyan] SSM config store.\n"
            "Shared config + API-key secrets are fetched from AWS at runtime (SSO/profile\n"
            "locally, instance-profile on a cluster). [bold]No secret is written to disk.[/bold]",
            title=f"scigent init --env {env}",
        )
    )

    values: dict[str, str] = dict(existing)
    # An explicit env value beats hydration (blank-aware fill), so a leftover plaintext key
    # would shadow the store. Drop the org-store secret keys the store now serves.
    removed = sorted(k for k in POINTER_KEYS if values.pop(k, None) is not None)
    if removed:
        console.print(f"  removed stale plaintext key(s) now served by the store: {', '.join(removed)}")
    # A key for a provider the user opted into (role_providers) is kept; every other model key is retired.
    role_providers = _effective_role_providers(cfg, existing)
    retired = sorted(k for k in retired_model_api_keys(role_providers) if values.pop(k, None) is not None)
    if retired:
        console.print(f"  removed model API key(s) SCIGENT no longer uses (subscription only): {', '.join(retired)}")
    kept = sorted(k for k in opted_in_model_api_keys(role_providers) if values.get(k))
    if kept:
        console.print(f"  kept model API key(s) for opted-in provider(s) ({ROLE_PROVIDERS_ENV}): {', '.join(kept)}")
    values["SCIGENT_CONFIG_SSM_ENV"] = env
    values["SCIGENT_ENV"] = env

    if env == "local":
        # An explicit --postgres/--no-postgres flag always wins; otherwise skip when
        # unattended, else ask. (dev/prod never bootstrap locally — their DB is in the store.)
        if postgres is not None:
            want_local = postgres
        elif non_interactive:
            want_local = False
        else:
            want_local = Confirm.ask("\n[bold]Bootstrap a local Postgres cluster?[/bold]", default=True)
        pg_password = _bootstrap_local_interactive(cfg, non_interactive=non_interactive) if want_local else None
        values = _apply_pg_env(values, password=pg_password, dev=False)
    else:
        # dev/prod: the store serves SCIGENT_DB_HOST/PORT/NAME + SCIGENT_DB_SECRET_ARN at runtime.
        # Drop any stale local-init leftovers (e.g. SCIGENT_DB_HOST=localhost + a local password
        # from a prior `scigent init` local) so they can't shadow the store — blank-aware hydration
        # won't override a non-blank localhost, and resolve_db_password would return the stale
        # local password before ever consulting the store's ARN.
        for key in _STORE_DB_KEYS:
            values.pop(key, None)

    written = write_env_file(values, config=cfg)
    console.print(f"\nWrote [cyan]{written}[/cyan] (mode 0600) — SCIGENT_CONFIG_SSM_ENV={env}.")
    console.print("Shared config + secrets load from the store on the next [bold]scigent[/bold] run.")
    console.print("Run [bold]scigent doctor[/bold] to verify (needs AWS creds for the store).")
    return 0


def _effective_role_providers(cfg: ScigentConfig, env_file_values: dict[str, str]) -> dict[str, str]:
    """``role_providers`` as the next run will see it: the config's (shell / already-loaded env), else the
    home env file's ``SCIGENT_ROLE_PROVIDERS`` (blank-aware, like :func:`apply_env_file_to_environ`)."""
    if cfg.role_providers:
        return dict(cfg.role_providers)
    return parse_role_providers(env_file_values.get(ROLE_PROVIDERS_ENV, ""))


def init_interactive(*, non_interactive: bool = False, postgres: bool | None = None, env: str | None = None) -> int:
    """Walk the user through local setup: model access, then the Postgres backend.

    Returns 0 when the configured model provider reports it can serve, non-zero otherwise. No API
    key is asked for (X1: subscription only) — the provider authenticates through its own login.

    When ``env`` is one of ``local|dev|prod``, runs the org-config-store flow
    (:func:`_init_env_mode`, SOFT-2190) instead: the shared config + secrets are served from SSM
    ``/scigent/<env>`` at runtime, so ``scigent init`` only persists the env selector — no secret
    is ever written to disk.
    """
    cfg = ScigentConfig.from_env()
    cfg.ensure_home()

    existing = load_env_file(cfg)

    if env is not None:
        return _init_env_mode(cfg, existing, env=env, non_interactive=non_interactive, postgres=postgres)

    console.print(
        Panel.fit(
            "[bold]SCIGENT v2 Onboarding[/bold]\n\n"
            "Models run on your subscription through the configured model provider — no API key is needed.\n"
            f"Settings are stored in [cyan]{env_file_path(cfg)}[/cyan] with mode 0600.",
            title="scigent init",
        )
    )

    # --- Model access (provider contract; never a metered call) ---
    console.print("\n[bold]1. Model access[/bold]")
    provider_name, problem = worker_provider_problem(cfg)
    if problem is None:
        console.print(f"  [green]✓[/green] provider {provider_name}: ready")
    else:
        console.print(f"  [red]✗[/red] provider {provider_name}: {problem}")
    auth = _check_auth_mode()
    console.print(f"  {auth.icon} sign-in: {auth.detail}")
    from scigent.credentials.org_config import opted_in_model_api_keys, retired_model_api_keys

    role_providers = _effective_role_providers(cfg, existing)
    for key, roles in sorted(opted_in_model_api_keys(role_providers).items()):
        if existing.get(key):
            console.print(f"  [green]✓[/green] {key} in the env file: in use for role(s) {', '.join(roles)}")
    unused = sorted(k for k in retired_model_api_keys(role_providers) if existing.get(k))
    if unused:
        console.print(f"  [yellow]note:[/yellow] {', '.join(unused)} in the env file is not used by SCIGENT")

    # --- Postgres backend (pg0 / SOFT-1842) ---
    pg_password, pg_dev = _run_postgres_section(cfg, non_interactive=non_interactive, postgres=postgres)

    # --- write ---
    values: dict[str, str] = dict(existing)
    # Telemetry defaults — setdefault so re-runs don't overwrite user edits.
    values.setdefault("SCIGENT_TELEMETRY_ENABLE", "0")
    values.setdefault("SCIGENT_TELEMETRY_LOG_PATH", str(cfg.scigent_home))
    # Verbose body capture (obs5/SOFT-1710) — opt-in, off by default; preserved from existing.
    values.setdefault("SCIGENT_TELEMETRY_VERBOSE", "0")

    values = _apply_pg_env(values, password=pg_password, dev=pg_dev)
    if pg_dev:
        # SOFT-2190: the hardcoded default dev/prod RDS ARN fallback was retired, so the dev
        # RDS password now comes from SCIGENT_DB_SECRET_ARN served by the /scigent/dev store. Opt this
        # machine in so hydration provides that ARN at runtime; without it resolve_db_password
        # would return None (loud fe_sendauth) and the dev connection would never authenticate.
        # (_apply_pg_env above already wrote DEV_PG_HOST — the store's dev host — and cleared the
        # password, so the store only needs to add the secret ARN.)
        values["SCIGENT_CONFIG_SSM_ENV"] = "dev"
        values["SCIGENT_ENV"] = "dev"

    written = write_env_file(values, config=cfg)
    console.print(f"\nWrote [cyan]{written}[/cyan] (mode 0600).")
    console.print("Run [bold]scigent doctor[/bold] anytime to recheck. Run [bold]scigent info[/bold] to see paths.")
    console.print()
    console.print("[bold]Memory[/bold] (loaded into the system prompt):")
    console.print(_memory_drop_locations())

    if pg_password:
        console.print()
        console.print("[bold]Local Postgres is now your backend.[/bold] Run [bold]scigent doctor[/bold] to verify.")
    elif pg_dev:
        console.print()
        console.print("[bold]scigent is pointed at Tahoe's dev RDS.[/bold]")
        console.print(
            "  password is fetched from AWS Secrets Manager at connect time — you need AWS creds\n"
            "  in the shell (aws-vault, SSO, or the usual AWS_* env vars). Run [bold]scigent doctor[/bold] to verify."
        )

    return 0 if problem is None else 1


# ---------- local Postgres bootstrap (pg0, SOFT-1842) ----------

PG_MAJOR = "17"  # matches the prod RDS major version
# Default password matches CI's POSTGRES_PASSWORD (.github/workflows/ci.yml) so a dev's
# local cluster lines up with the CI Postgres job. Also matches the value hardcoded in
# docker-compose.local.yml — keep the three in sync.
DEFAULT_LOCAL_PG_PASSWORD = "postgres"
# Debian PGDG layout installed by the scigent_base_img (docker/scigent_base_img/Dockerfile).
_PG_BIN_DIR = Path(f"/usr/lib/postgresql/{PG_MAJOR}/bin")
# Docker Compose file for local dev infra (Postgres today; Redis next per SOFT-1899). The non-root
# dev flow uses this instead of the native bootstrap — docker sidesteps the initdb/pg_ctl/peer-auth
# dance and gives us one primitive to add future services against. A root process (e.g. inside a
# container image with PG installed) uses bootstrap_local_postgres (root + sudo + native cluster).
COMPOSE_FILE = Path(__file__).resolve().parent.parent / "docker-compose.local.yml"
# Tahoe dev RDS host — the "connect to dev" option in `scigent init`. Password is resolved
# from AWS Secrets Manager at engine-build time (see scigent/state/credentials.py); we don't
# store it in .env. Kept next to the local-PG constants because the two are alternatives
# for the same step 5 of `scigent init`.
DEV_PG_HOST = "tahoe-scigent-db-dev.cab3kwx1wxmf.us-west-2.rds.amazonaws.com"


BootstrapReason = Literal["docker_missing", "docker_daemon_stopped", "compose_file_missing", "runtime_error"]


@dataclass
class PostgresBootstrapResult:
    """Outcome of :func:`bootstrap_local_postgres` or :func:`bootstrap_local_compose`.

    ``skipped`` means the operation was a clean no-op (e.g. Postgres not installed on
    a macOS dev box); ``ok`` means a live cluster was verified. ``password`` is the
    resolved password the caller should persist to ``.env``.

    ``reason`` is a typed tag that lets :func:`bootstrap_local` decide whether to fall
    back to the native path — string-matching ``detail`` would silently stop working
    the next time someone rephrases the error message. ``None`` for happy-path results
    and for the native bootstrap (which the dispatcher never inspects).
    """

    ok: bool
    skipped: bool
    password: str
    data_dir: Path
    detail: str
    reason: BootstrapReason | None = None


def _find_pg_binaries() -> dict[str, str] | None:
    """Locate ``initdb`` / ``pg_ctl`` / ``psql`` for Postgres 17.

    Prefers the Debian PGDG install dir (:data:`_PG_BIN_DIR`), then falls back to
    ``PATH``. Returns ``{name: absolute_path}`` for all three, or ``None`` if ANY is
    missing — the signal for the caller to skip the bootstrap cleanly.
    """
    names = ("initdb", "pg_ctl", "psql")
    found: dict[str, str] = {}
    for name in names:
        candidate = _PG_BIN_DIR / name
        if candidate.exists():
            found[name] = str(candidate)
            continue
        which = shutil.which(name)
        if which:
            found[name] = which
        else:
            return None
    return found


def _resolve_local_pg_password(cfg: ScigentConfig) -> str:
    """Password for the local cluster: reuse an existing ``SCIGENT_DB_PASSWORD`` (from the
    ``.env`` file, then the process env), else the CI-matching default ``"postgres"``."""
    from_file = load_env_file(cfg).get("SCIGENT_DB_PASSWORD", "").strip()
    if from_file:
        return from_file
    from_env = os.environ.get("SCIGENT_DB_PASSWORD", "").strip()
    return from_env or DEFAULT_LOCAL_PG_PASSWORD


def _as_postgres(argv: list[str], *, drop_root: bool) -> list[str]:
    """Prefix ``argv`` with ``sudo -u postgres`` when we must drop root — Postgres refuses
    to run ``initdb``/``pg_ctl`` as root. A no-op when already an unprivileged user."""
    return ["sudo", "-u", "postgres", *argv] if drop_root else argv


def _run(argv: list[str]) -> subprocess.CompletedProcess:
    """Run a command, capturing output and raising CalledProcessError on non-zero exit."""
    return subprocess.run(argv, capture_output=True, text=True, check=True)


def _prepare_data_dir(data_dir: Path, *, drop_root: bool) -> None:
    """Create ``data_dir`` and, when dropping to the postgres user, hand it ownership and
    make every ancestor traversable so ``postgres`` can reach it under ``~/.scigent_v2``."""
    data_dir.mkdir(parents=True, exist_ok=True)
    if not drop_root:
        return
    _run(["chown", "postgres:postgres", str(data_dir)])
    p = data_dir.parent
    while True:
        _run(["chmod", "o+x", str(p)])
        if p == p.parent:  # reached filesystem root
            break
        p = p.parent


def _pg_running(pg_ctl: str, data_dir: Path, *, drop_root: bool) -> bool:
    """True iff a server is running for ``data_dir``. ``pg_ctl status`` returns 0 when
    running, 3 when stopped, 4 for a bad/empty data dir — treat only 0 as running."""
    proc = subprocess.run(
        _as_postgres([pg_ctl, "-D", str(data_dir), "status"], drop_root=drop_root),
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def _port_open(host: str, port: int, *, timeout: float = 1.0) -> bool:
    """True iff something is already accepting TCP connections on ``host:port``.

    Used as a fallback to ``_pg_running`` (which only recognizes *our own* data dir's
    postmaster via its PID file): a stray Postgres — a system service, a container, or
    another data dir that raced us to the port — won't show up in ``pg_ctl status`` but
    will still hold the socket, so starting our own would just fail with "address already
    in use". Checking the port directly lets us recognize and reuse it instead.
    """
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _initdb_if_needed(bins: dict[str, str], data_dir: Path, *, drop_root: bool) -> bool:
    """Create the cluster if ``data_dir`` isn't already initialized. Returns True if it ran.

    ``--auth-host=scram-sha-256`` makes TCP connections require the real password handshake
    (prod shape). Local auth splits by environment because peer auth demands the OS user
    match the DB role:

    - ``drop_root=True`` (running as root) → ``--auth-local=peer``: every local
      call is wrapped in ``sudo -u postgres`` so OS user ``postgres`` maps 1:1 to DB role
      ``postgres``.
    - ``drop_root=False`` (macOS/Linux dev) → ``--auth-local=trust``: the developer's OS
      user isn't ``postgres``, so peer would refuse the ``-U postgres`` login. Trust is
      acceptable **under a single-user dev-laptop threat model** — Postgres's default
      ``unix_socket_permissions`` is ``0777``, so *any* local UID can hit the socket,
      which is fine when the dev owns the machine but is a real gap on a shared dev
      VDI or multi-user server (do not reuse this pattern there). TCP still requires
      the real password (scram-sha-256).
    """
    if (data_dir / "PG_VERSION").exists():
        return False
    _prepare_data_dir(data_dir, drop_root=drop_root)
    auth_local = "peer" if drop_root else "trust"
    _run(
        _as_postgres(
            [
                bins["initdb"],
                "-D",
                str(data_dir),
                "--username=postgres",
                "--auth-host=scram-sha-256",
                f"--auth-local={auth_local}",
            ],
            drop_root=drop_root,
        )
    )
    return True


def _start_if_needed(bins: dict[str, str], data_dir: Path, *, drop_root: bool, port: int = 5432) -> bool:
    """Start the server if it isn't running. Returns True if it started one. ``-w`` waits
    until the server accepts connections; ``-o "-p {port}"`` pins the port.

    Also skips when *some* server already owns ``port`` even if it isn't ours (different
    data dir, a system service, ...) — see :func:`_port_open`. Starting a second postmaster
    on an occupied port doesn't queue behind it, it just fails to bind and exits; the port
    being reachable at all means a server is already there for ``_apply_password`` /
    ``_create_db_if_needed`` / ``_verify_connection`` to use.
    """
    if _pg_running(bins["pg_ctl"], data_dir, drop_root=drop_root):
        return False
    if _port_open("localhost", port):
        return False
    log = data_dir / "pg.log"
    _run(
        _as_postgres(
            [bins["pg_ctl"], "-D", str(data_dir), "-l", str(log), "-o", f"-p {port}", "-w", "start"],
            drop_root=drop_root,
        )
    )
    return True


def _psql_postgres(bins: dict[str, str], sql: str, *, dbname: str = "postgres", drop_root: bool) -> str:
    """Run ``sql`` over the local socket as the postgres role; return trimmed stdout.

    ``-U postgres`` is explicit so the login role is always ``postgres``, regardless of
    the OS user psql inherits: as root the ``sudo -u postgres`` wrapper matches
    peer auth, and on macOS dev (``--auth-local=trust``) the OS user is the developer
    who has no matching DB role. ``-tA`` gives tuples-only unaligned output.
    """
    proc = _run(_as_postgres([bins["psql"], "-U", "postgres", "-d", dbname, "-tAc", sql], drop_root=drop_root))
    return proc.stdout.strip()


def _apply_password(bins: dict[str, str], password: str, *, drop_root: bool) -> None:
    """Set the postgres role's password. Single quotes in the password are escaped (doubled)
    for the SQL string literal; argv is passed as a list, so there is no shell layer to escape."""
    safe = password.replace("'", "''")
    _psql_postgres(bins, f"ALTER USER postgres PASSWORD '{safe}'", drop_root=drop_root)


def _create_db_if_needed(bins: dict[str, str], db_name: str, *, drop_root: bool) -> bool:
    """Create ``db_name`` if absent. Returns True if it created one. CREATE DATABASE can't run
    in a transaction, so it goes through a plain ``psql -c``. ``db_name`` is escaped for both the
    string-literal (SELECT) and identifier (CREATE) contexts."""
    lit = db_name.replace("'", "''")  # string-literal context
    ident = db_name.replace('"', '""')  # identifier context
    exists = _psql_postgres(bins, f"SELECT 1 FROM pg_database WHERE datname = '{lit}'", drop_root=drop_root)
    if exists == "1":
        return False
    _psql_postgres(bins, f'CREATE DATABASE "{ident}"', drop_root=drop_root)
    return True


def _verify_connection(password: str, db_name: str, *, host: str = "localhost", port: int = 5432) -> str:
    """Connect over TCP with the password (exercising scram) and return the server version."""
    import psycopg

    with psycopg.connect(host=host, port=port, user="postgres", password=password, dbname=db_name) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT version()")
            row = cur.fetchone()
    return row[0] if row else ""


def bootstrap_local_postgres(
    cfg: ScigentConfig, *, non_interactive: bool = False, home: Path | None = None
) -> PostgresBootstrapResult:
    """Bring up a local Postgres 17 cluster for dev, idempotently.

    initdb → start → set password → create the ``cfg.db_name`` DB → verify over TCP. Safe
    to re-run: each step no-ops when already done. Returns a skipped result (never raises)
    when Postgres 17 isn't installed, and a failed result (with the error tail) on any
    subprocess/psycopg error — this is an interactive setup step that must degrade to a
    message rather than a traceback.

    ``non_interactive`` is accepted for symmetry with the caller; the bootstrap itself is
    non-interactive regardless (no prompts inside).

    The data dir is always the *shared* default home's ``pgdata`` — ``(home or
    Path.home()) / DEFAULT_HOME_DIRNAME``, never ``cfg.scigent_home`` — mirroring
    :mod:`scigent.worktree`'s "one cluster, many databases" design (see its module docstring).
    A worktree's ``.env`` redirects ``SCIGENT_HOME`` (and therefore ``cfg.scigent_home``) to a
    private per-branch home; deriving the data dir from that would ``initdb`` + start a
    whole separate cluster per worktree, all still hardcoded to port 5432 — the first one
    up wins the port and every other worktree's bootstrap fails with "address already in
    use". One cluster, addressed the same way regardless of which worktree is asking, and
    each worktree still only ``CREATE DATABASE``s its own database inside it.
    """
    data_dir = (home or Path.home()) / DEFAULT_HOME_DIRNAME / "pgdata"
    password = _resolve_local_pg_password(cfg)

    bins = _find_pg_binaries()
    if bins is None:
        return PostgresBootstrapResult(
            ok=False,
            skipped=True,
            password=password,
            data_dir=data_dir,
            detail=(
                f"Postgres {PG_MAJOR} not found — use the docker/scigent_base_img image "
                f"or install postgresql-{PG_MAJOR}, then re-run `scigent init`."
            ),
        )

    drop_root = os.geteuid() == 0
    db_name = cfg.db_name
    try:
        _initdb_if_needed(bins, data_dir, drop_root=drop_root)
        _start_if_needed(bins, data_dir, drop_root=drop_root)
        _apply_password(bins, password, drop_root=drop_root)
        _create_db_if_needed(bins, db_name, drop_root=drop_root)
        version = _verify_connection(password, db_name)
    except subprocess.CalledProcessError as exc:
        tail = (exc.stderr or str(exc)).strip().splitlines()
        return PostgresBootstrapResult(
            ok=False,
            skipped=False,
            password=password,
            data_dir=data_dir,
            detail=f"bootstrap failed: {tail[-1] if tail else exc}",
        )
    except Exception as exc:  # noqa: BLE001 — interactive bootstrap: psycopg/OS errors degrade to a
        # message, not a traceback. (This is a UX step, not the fail-fast identity-resolution path.)
        return PostgresBootstrapResult(
            ok=False,
            skipped=False,
            password=password,
            data_dir=data_dir,
            detail=f"bootstrap failed: {exc}",
        )

    return PostgresBootstrapResult(
        ok=True,
        skipped=False,
        password=password,
        data_dir=data_dir,
        detail=version,
    )


# ---------- docker-compose bootstrap (SOFT-1844, non-root path) ----------


def _docker_daemon_running() -> bool:
    """Return True iff the Docker daemon is accepting connections. Fast probe
    (``docker info`` is <1s; falls back to False on the "daemon socket not found"
    error path we want to detect). ``docker compose version`` doesn't need the
    daemon and can't be used for this — the plugin-present vs daemon-running
    dimensions are separate.
    """
    try:
        subprocess.run(["docker", "info"], capture_output=True, check=True, timeout=5)
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        return False


def _find_docker_compose() -> list[str] | None:
    """Locate an invocation of docker compose. Returns the argv prefix (e.g.
    ``["docker", "compose"]`` for the v2 plugin, or ``["docker-compose"]`` for the
    v1 legacy binary) or ``None`` if neither is available.

    The v2 plugin ships inside modern Docker CLIs; ``docker compose version``
    exits 0 when the plugin is installed and non-zero when it isn't. The v1
    binary is deprecated but still on some dev machines — kept as a fallback so
    a dev with an older setup isn't blocked.
    """
    if shutil.which("docker"):
        try:
            subprocess.run(["docker", "compose", "version"], capture_output=True, check=True)
            return ["docker", "compose"]
        except (subprocess.CalledProcessError, FileNotFoundError):
            pass
    legacy = shutil.which("docker-compose")
    if legacy:
        return [legacy]
    return None


def bootstrap_local_compose(cfg: ScigentConfig, *, non_interactive: bool = False) -> PostgresBootstrapResult:
    """Bring up the local Postgres 17 container via ``docker compose up -d --wait``.

    Skips cleanly (never raises) when docker isn't installed or the compose file
    is missing — the caller falls back to :func:`bootstrap_local_postgres`. On
    success, verifies with a TCP connect and returns the server version. Safe to
    re-run: compose is idempotent (already-healthy services stay running).

    ``non_interactive`` is accepted for symmetry with the caller; the bootstrap
    itself is non-interactive regardless.
    """
    # Compose hardcodes password + db name so the runtime + compose file + CI all agree —
    # DO NOT re-resolve via _resolve_local_pg_password here (a dev with an old
    # SCIGENT_DB_PASSWORD in .env would produce a mismatch with the container).
    password = DEFAULT_LOCAL_PG_PASSWORD
    db_name = "scigent_dev"

    compose = _find_docker_compose()
    if compose is None:
        return PostgresBootstrapResult(
            ok=False,
            skipped=True,
            password=password,
            data_dir=COMPOSE_FILE,
            detail="docker (with compose plugin) not found — install Docker Desktop or fall back to native bootstrap.",
            reason="docker_missing",
        )
    if not COMPOSE_FILE.exists():
        return PostgresBootstrapResult(
            ok=False,
            skipped=True,
            password=password,
            data_dir=COMPOSE_FILE,
            detail=f"compose file missing at {COMPOSE_FILE} (checkout issue?)",
            reason="compose_file_missing",
        )
    # Distinct from docker_missing: the CLI + compose plugin exist but the daemon isn't
    # up. Probing here (before `up`) surfaces a specific reason the caller can prompt on
    # ("start Docker Desktop?") instead of a generic runtime_error from a compose-up
    # failure whose stderr the dev has to read to figure out what went wrong.
    if not _docker_daemon_running():
        return PostgresBootstrapResult(
            ok=False,
            skipped=True,
            password=password,
            data_dir=COMPOSE_FILE,
            detail="Docker is installed but the daemon isn't running.",
            reason="docker_daemon_stopped",
        )

    try:
        # --wait: block until healthchecks are green (compose v2.1.1+, standard with modern Docker).
        _run([*compose, "-f", str(COMPOSE_FILE), "up", "-d", "--wait"])
        version = _verify_connection(password, db_name)
    except subprocess.CalledProcessError as exc:
        tail = (exc.stderr or str(exc)).strip().splitlines()
        return PostgresBootstrapResult(
            ok=False,
            skipped=False,
            password=password,
            data_dir=COMPOSE_FILE,
            detail=f"docker compose up failed: {tail[-1] if tail else exc}",
            reason="runtime_error",
        )
    except Exception as exc:  # noqa: BLE001 — mirror bootstrap_local_postgres: UX-path, no traceback.
        return PostgresBootstrapResult(
            ok=False,
            skipped=False,
            password=password,
            data_dir=COMPOSE_FILE,
            detail=f"docker compose bootstrap failed: {exc}",
            reason="runtime_error",
        )

    return PostgresBootstrapResult(
        ok=True,
        skipped=False,
        password=password,
        data_dir=COMPOSE_FILE,
        detail=f"{version} (via docker compose)",
    )


def bootstrap_local(cfg: ScigentConfig, *, non_interactive: bool = False) -> PostgresBootstrapResult:
    """Dispatch the "local" branch of `scigent init` step 5.

    - Root (e.g. a container image): :func:`bootstrap_local_postgres` — native cluster.
    - Non-root (macOS / Linux dev): :func:`bootstrap_local_compose` — Postgres in a
      container. Falls back to the native bootstrap when Docker isn't installed, so a
      dev with Homebrew's postgresql + no Docker is not stuck.

    Root stays on the native path deliberately: a base image that runs as root typically already
    has PG17 installed and running as `postgres`, and has no docker socket to talk to.
    """
    if os.geteuid() == 0:
        return bootstrap_local_postgres(cfg, non_interactive=non_interactive)
    result = bootstrap_local_compose(cfg, non_interactive=non_interactive)
    # Only fall back on the docker-missing flavor of skip. A broken compose file
    # (compose_file_missing) or a failed `up` (runtime_error) is a real problem the
    # dev should see, not silently paper over with the native path. Branching on the
    # typed reason (not a substring of detail) keeps the fallback stable when someone
    # tweaks the error message wording.
    if result.reason == "docker_missing":
        return bootstrap_local_postgres(cfg, non_interactive=non_interactive)
    return result


def _apply_pg_env(values: dict[str, str], *, password: str | None, dev: bool = False) -> dict[str, str]:
    """Return ``values`` with Postgres keys applied for the chosen backend (pure — no I/O).

    SOFT-1847: SCIGENT is Postgres-only, so this only writes connection knobs
    (host/port/password). ``SCIGENT_DB_DIALECT`` is no longer written — the validator
    hard-errors on anything other than ``postgresql``, and the default is PG.

    Exclusive shapes:

    - ``dev=True``: point at Tahoe's dev RDS. Sets host/port and CLEARS
      ``SCIGENT_DB_PASSWORD`` (so :func:`resolve_db_password` falls through to AWS Secrets
      Manager). Empty values are dropped by :func:`write_env_file` so the keys don't
      linger as literal blanks in the file.
    - ``password`` given: local bootstrap succeeded — write the password +
      ``SCIGENT_DB_HOST=localhost`` + ``SCIGENT_DB_PORT=5432``. There is no opt-out on a
      Postgres-only tree; a successful local bootstrap always becomes the backend.
    - ``password is None`` and ``dev`` False (bootstrap skipped/failed) → unchanged.
    """
    if dev:
        out = dict(values)
        out["SCIGENT_DB_HOST"] = DEV_PG_HOST
        out["SCIGENT_DB_PORT"] = "5432"
        out["SCIGENT_DB_PASSWORD"] = ""  # cleared → AWS SM resolves; blank drops from .env
        return out
    if not password:
        return values
    out = dict(values)
    out["SCIGENT_DB_PASSWORD"] = password
    out["SCIGENT_DB_HOST"] = "localhost"
    out["SCIGENT_DB_PORT"] = "5432"
    return out


# ---------- doctor ----------


def _check_python() -> CheckResult:
    v = sys.version_info
    ok = (v.major, v.minor) >= (3, 10)
    detail = f"Python {platform.python_version()} ({sys.executable})"
    if not ok:
        detail += " — requires >= 3.10"
    return CheckResult(name="python", ok=ok, detail=detail)


def _check_dep(name: str, attr: str | None = None) -> CheckResult:
    try:
        mod = importlib.import_module(name)
        version = getattr(mod, "__version__", "unknown") if attr is None else getattr(mod, attr, "unknown")
        return CheckResult(name=name, ok=True, detail=f"v{version}")
    except ImportError as exc:
        return CheckResult(name=name, ok=False, detail=str(exc))


def _check_pth_not_hidden() -> CheckResult:
    """macOS-specific advisory: warn if any .pth in site-packages has UF_HIDDEN set.

    CPython >=3.13 silently skips hidden .pth files in site-packages (a security
    hardening; backported to 3.12.x/3.11.x patch releases). The ``scigent`` CLI —
    whose wrapper is written by ``scripts/fix_macos_hidden.sh`` (called from
    the worktree flow) — doesn't care (the wrapper hardcodes
    sys.path), but other tooling that relies on .pth resolution does — pytest
    plugins, IDE Python language servers, ``python -m scigent``, etc. So we flag it
    for awareness, not as a blocking failure.

    Note: this scans *all* ``*.pth`` files because the editable-install marker
    name depends on the build backend — ``_editable_impl_scigent.pth`` (hatchling,
    used here by both pip and uv); other backends differ (e.g. setuptools'
    ``__editable__*.pth``). It can only run when ``scigent doctor``
    itself runs; a venv whose ``scigent`` wrapper is the stock console script will
    have already failed to import before reaching here — that case is repaired by
    ``scripts/fix_macos_hidden.sh``, not by this advisory.
    """
    if sys.platform != "darwin":
        return CheckResult(name="pth_visibility", ok=True, detail="not applicable on this OS")
    try:
        import stat as _stat

        uf_hidden = getattr(_stat, "UF_HIDDEN", 0)
        for site_dir in [Path(p) for p in sys.path if p.endswith("site-packages")]:
            for pth in site_dir.glob("*.pth"):
                flags = getattr(pth.stat(), "st_flags", 0)
                if flags & uf_hidden:
                    return CheckResult(
                        name="pth_visibility",
                        ok=False,
                        detail=(
                            f"{pth} is macOS-hidden (UF_HIDDEN), so CPython skips it — any hidden .pth "
                            "in site-packages is ignored (it may or may not be the editable marker). The "
                            "`scigent` CLI may still work (its fix_macos_hidden.sh wrapper hardcodes sys.path), "
                            "but `python -m scigent`, pytest, and IDE language servers won't see the "
                            f"package. Fix: `bash scripts/fix_macos_hidden.sh` or `chflags -R nohidden {site_dir}`"
                        ),
                    )
        return CheckResult(name="pth_visibility", ok=True, detail="no hidden .pth files")
    except Exception as exc:  # noqa: BLE001
        return CheckResult(name="pth_visibility", ok=True, detail=f"check skipped: {exc}")


# obs2b / SOFT-1716: advisory floor for W3C `traceparent` propagation into the
# Claude Code worker subprocess. The completed SPIKE verified propagation works on
# claude-agent-sdk 0.2.88 (the version whose `subprocess_cli.py` injects the header);
# the true minimum isn't otherwise documented, so this is a WARN, not a hard failure —
# `claude_sdk_traceparent` is deliberately kept OUT of run_doctor's `required` set.
_MIN_SDK_TRACEPARENT = "0.2.88"


def _version_lt(version: str, floor: str) -> bool | None:
    """Return True if ``version`` < ``floor``, False if >=, or None if unparseable.

    Prefers ``packaging.version.Version`` (a common transitive dep) and falls back
    to a dotted-int tuple parse. Odd / non-PEP440 strings return None so the caller
    can treat them as "can't tell" rather than crashing doctor.
    """
    try:
        from packaging.version import InvalidVersion, Version

        try:
            return Version(version) < Version(floor)
        except InvalidVersion:
            return None
    except ImportError:
        pass

    # Fallback: dotted-int tuple compare (e.g. "0.2.88" -> (0, 2, 88)).
    def _parse(s: str) -> tuple[int, ...] | None:
        parts = s.split(".")
        out: list[int] = []
        for p in parts:
            if not p.isdigit():
                return None
            out.append(int(p))
        return tuple(out) if out else None

    v = _parse(version)
    f = _parse(floor)
    if v is None or f is None:
        return None
    return v < f


def _check_claude_sdk_traceparent() -> CheckResult:
    """Advisory (obs2b / SOFT-1716): warn if claude-agent-sdk is too old to propagate
    W3C ``traceparent`` into the Claude Code worker subprocess.

    When the SDK predates the floor (``_MIN_SDK_TRACEPARENT``), its ``subprocess_cli.py``
    may not inject the ``traceparent`` header, so worker telemetry can't correlate into
    the kernel's OTel trace. This is a report-only WARN (shows ✗ + a detail) and is NOT
    in run_doctor's ``required`` set, so an old SDK never flips doctor's exit code.
    """
    name = "claude_sdk_traceparent"
    try:
        mod = importlib.import_module("claude_agent_sdk")
    except ImportError as exc:
        return CheckResult(name=name, ok=False, detail=f"claude-agent-sdk not installed: {exc}")

    version = getattr(mod, "__version__", None)
    if not version:
        return CheckResult(
            name=name,
            ok=True,
            detail=f"claude-agent-sdk version unknown (no __version__); assuming >= {_MIN_SDK_TRACEPARENT}",
        )

    older = _version_lt(str(version), _MIN_SDK_TRACEPARENT)
    if older is None:
        return CheckResult(
            name=name,
            ok=True,
            detail=f"could not parse claude-agent-sdk version '{version}'; assuming >= {_MIN_SDK_TRACEPARENT}",
        )
    if older:
        return CheckResult(
            name=name,
            ok=False,
            detail=(
                f"claude-agent-sdk v{version} < {_MIN_SDK_TRACEPARENT} — may not propagate W3C `traceparent` "
                "into the Claude Code worker subprocess (obs2b / SOFT-1716), so worker telemetry can't "
                f"correlate into the kernel trace. Upgrade `claude-agent-sdk` to >= {_MIN_SDK_TRACEPARENT}."
            ),
        )
    return CheckResult(
        name=name,
        ok=True,
        detail=f"v{version} ≥ {_MIN_SDK_TRACEPARENT} (traceparent propagation)",
    )


def _check_retired_datadog_env() -> CheckResult | None:
    """Advisory: name any leftover Datadog env vars, which are now ignored.

    The Datadog LLM-Obs sink was removed; OTLP (``SCIGENT_OTEL_ENDPOINT``) and the native JSONL
    span log are the supported telemetry outputs. A stale ``DD_*`` / ``DATADOG_*`` var must not
    break anything, so this is report-only (never in ``required``) and returns ``None`` when no
    such var is set. Only variable NAMES are reported — never values (``DD_API_KEY`` is a secret).
    """
    names = sorted(k for k in os.environ if k.startswith(_RETIRED_DATADOG_ENV_PREFIXES))
    if not names:
        return None
    return CheckResult(
        name="datadog_env",
        ok=True,
        detail="ignored (Datadog sink removed; use SCIGENT_OTEL_ENDPOINT): " + ", ".join(names),
    )


def _check_state_db() -> CheckResult:
    """Verify state DB is reachable; auto-initialize if missing (idempotent).

    SCIGENT is Postgres-only (SOFT-1847); reports host/port/db.
    """
    cfg = ScigentConfig.from_env()
    try:
        from scigent.state.db import get_state_db

        db = get_state_db(cfg)  # auto-creates schema if absent
        db.get_session("")  # one cheap round trip proves the connection, not just the engine
        detail = f"{cfg.db_host}:{cfg.db_port}/{cfg.db_name} (postgres)"
        return CheckResult(name="state_db", ok=True, detail=detail)
    except Exception as exc:  # noqa: BLE001
        return CheckResult(name="state_db", ok=False, detail=str(exc))


def _check_worktree_isolation() -> CheckResult:
    """Report whether this checkout has its own state DB, or is sharing one.

    Advisory, NOT in ``required``: a main checkout legitimately runs on the shared database, and
    the nine worktrees that predate ``scigent worktree init`` would otherwise all fail doctor. But a
    worktree on the shared DB is exactly the condition that lets one branch's Alembic head brick
    every other checkout, so it is worth a visible red line.

    Pure env + filesystem — no database round-trip, so it cannot spend the 2-second doctor budget.
    """
    try:
        from scigent.worktree import isolation_status

        ok, detail = isolation_status(ScigentConfig.from_env())
        return CheckResult(name="worktree_isolation", ok=ok, detail=detail)
    except Exception as exc:  # noqa: BLE001 — a diagnostic must never break doctor
        return CheckResult(name="worktree_isolation", ok=True, detail=f"unavailable ({exc})")


def _check_env_file() -> CheckResult:
    path = env_file_path()
    if not path.exists():
        # An isolated worktree keeps everything in its repo-root `.env` (see `scigent.worktree`) and
        # deliberately has no `<SCIGENT_HOME>/.env`. Report that file instead of telling a correctly
        # provisioned worktree to run `scigent init` — the autoload reads it either way.
        try:
            from scigent.worktree import nearest_env_file

            nearest = nearest_env_file()
        except Exception:  # noqa: BLE001 — a diagnostic must never break doctor
            nearest = None
        if nearest is not None:
            path = nearest
        else:
            return CheckResult(
                name="env_file",
                ok=False,
                detail=f"no {path} — run `scigent init`",
            )
    mode = oct(path.stat().st_mode & 0o777)
    detail = f"{path} (mode {mode})"
    # SOFT-2399: an env file may not set a capability flag, and the merge paths only log at
    # WARNING — which on a default install reaches `logging.lastResort` and nothing else. Report
    # it durably here, or an operator who added the key by hand has no way to learn it is inert.
    # Report-only: a denylisted key is refused, not dangerous, so it must not flip `ok`.
    try:
        from scigent.worktree import nearest_env_file, read_env_file

        # Scan the file actually being REPORTED (which may be a worktree's repo-root `.env`), not
        # unconditionally `<SCIGENT_HOME>/.env` — the denylist is enforced by both loaders.
        ignored = sorted(k for k in read_env_file(path) if env_file_key_denied(k))
        # The walked-up file the autoload actually merges has stricter rules (DB routing, home
        # scope); report what IT drops too, so a key moved out of a repo `.env` is not silent.
        nearest = nearest_env_file()
        if nearest is not None and nearest != path:
            ignored += sorted(
                f"{k} ({nearest})" for k, v in read_env_file(nearest).items() if walkup_env_key_denied(k, v)
            )
        elif path == nearest:
            ignored = sorted(k for k, v in read_env_file(path).items() if walkup_env_key_denied(k, v))
    except Exception as exc:  # noqa: BLE001 — a diagnostic must never break doctor
        try:
            rendered = f"{type(exc).__name__}: {exc}"
        except Exception:  # noqa: BLE001
            rendered = "unrenderable exception"
        detail += f", denylisted-key scan UNAVAILABLE ({rendered})"
    else:
        if ignored:
            detail += (
                f", IGNORED (env files may not set these; export them in your shell or put DB keys in "
                f"<SCIGENT_HOME>/.env): {', '.join(ignored)}"
            )
    return CheckResult(name="env_file", ok=True, detail=detail)


def _check_worker_provider(cfg: ScigentConfig) -> CheckResult:
    """The configured model provider, asked through the provider contract (X1; model-free)."""
    name, problem = worker_provider_problem(cfg)
    if problem is not None:
        return CheckResult(name="worker_provider", ok=False, detail=f"{name}: {problem}")
    return CheckResult(name="worker_provider", ok=True, detail=f"{name}: ready")


def _check_role(cfg: ScigentConfig) -> CheckResult:
    """Surface the resolved privilege role + its source (d6 / SOFT-1412).

    Informational (always ``ok=True``): the smoke surface so an operator can confirm
    they're not silently in ``user`` mode (or vice-versa) on every install.
    """
    from scigent.profile.role import resolve_role_with_source

    role, source = resolve_role_with_source(cfg)
    return CheckResult(name="role", ok=True, detail=f"{role} (source: {source})")


def _check_system_profile(cfg: ScigentConfig) -> CheckResult:
    """System profile and the caps the capacity manager derives from it (advisory).

    Probes fresh rather than reading the memoized manager, so doctor never starts its loop.
    ``ok=False`` only when the probe itself fails, or the manager is on and memory is at red pressure.
    """
    name = "system_profile"
    try:
        from scigent.runtime.capacity import CapacityManager, classify_pressure

        mgr = CapacityManager(cfg)
        sample, caps = mgr.last_sample, mgr.caps
    except Exception as exc:  # noqa: BLE001 — advisory row
        return CheckResult(name=name, ok=False, detail=f"probe failed: {type(exc).__name__}: {exc}")
    assert sample is not None
    pressure = classify_pressure(sample.avail_mb, caps.reserve_mb)
    mode = "capacity manager on" if mgr.enabled else "capacity manager off (static caps)"
    detail = (
        f"{sample.platform}, {sample.cores_logical} cores, {sample.total_mb / 1024:.1f} GB RAM "
        f"({sample.avail_mb / 1024:.1f} GB avail, probe {sample.source}); profile {mgr.profile}; {mode}; "
        f"live {caps.max_live_sessions}, fan-outs {caps.max_fanout_processes} x {caps.max_children_per_fanout} children"
    )
    if mgr.enabled:
        detail += f"; CLI budget {caps.cli_budget_mb:.0f} MB, reserve {caps.reserve_mb:.0f} MB, pressure {pressure}"
    detail += f"; persistent_sessions={int(cfg.persistent_sessions)}, fanout_mode={cfg.fanout_mode}"
    # Red only flips the row when the manager is on: that is when red pressure queues every spawn.
    return CheckResult(name=name, ok=not (mgr.enabled and pressure == "red"), detail=detail)


def _check_auth_mode() -> CheckResult:
    """How the Claude Code worker authenticates, and which CLI config dir it uses (advisory)."""
    name = "auth_mode"
    try:
        from scigent.model.providers.worker_env import resolve_worker_config_dir, worker_auth_mode

        mode = worker_auth_mode()
    except Exception as exc:  # noqa: BLE001 — advisory row
        return CheckResult(name=name, ok=True, detail=f"unavailable ({type(exc).__name__}: {exc})")
    if mode == "login":
        return CheckResult(name=name, ok=True, detail="claude login credentials (default CLI config dir)")
    config_dir = resolve_worker_config_dir()
    # Writable = the dir (or its nearest existing ancestor, since the worker creates it lazily) accepts writes.
    probe = config_dir
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    writable = probe.is_dir() and os.access(probe, os.W_OK)
    detail = (
        f"{mode}; CLI config dir {config_dir} ({'writable' if writable else 'NOT writable'}); "
        "note: sessions created before switching to this auth mode reseed once on their next turn"
    )
    return CheckResult(name=name, ok=writable, detail=detail)


def _check_registries() -> list[CheckResult]:
    from scigent.agents.registry import get_agents_registry
    from scigent.skills.index import get_skills_index
    from scigent.tools.registry import get_tools_registry

    out: list[CheckResult] = []
    q_counts: list[tuple[str, int]] = []

    def _count_quarantined(reg, label: str) -> None:
        # Surfacing must never break doctor; a registry without list_quarantined
        # (or one that errors) simply contributes nothing.
        try:
            n = len(reg.list_quarantined())
        except Exception:  # noqa: BLE001
            return
        if n:
            q_counts.append((label, n))

    try:
        reg = get_tools_registry()
        tools = reg.list_all()
        out.append(CheckResult(name="tools_registry", ok=bool(tools), detail=f"{len(tools)} manifests"))
        _count_quarantined(reg, "tools")
    except Exception as exc:  # noqa: BLE001
        out.append(CheckResult(name="tools_registry", ok=False, detail=str(exc)))
    try:
        reg = get_skills_index(user_id="local", project_id="default")
        skills = reg.list_all()
        out.append(CheckResult(name="skills_index", ok=bool(skills), detail=f"{len(skills)} skills"))
        _count_quarantined(reg, "skills")
    except Exception as exc:  # noqa: BLE001
        out.append(CheckResult(name="skills_index", ok=False, detail=str(exc)))
    try:
        reg = get_agents_registry()
        agents = reg.list_all()
        # SOFT-2359: a persona refused for an IDENTITY reason (a name colliding with one
        # already loaded, or a reserved system name) is dropped silently as far as the
        # operator is concerned — `scigent/` never configures logging, so the registry's
        # logger.error reaches only logging.lastResort. Surface the count here so
        # "11 personas" stops reading as "nothing was dropped". REPORT-ONLY like the
        # quarantine row: it rides the existing detail string rather than adding a
        # CheckResult, so it can never flip doctor red.
        detail = f"{len(agents)} personas"

        def _refusal_fragment(method: str, kind: str) -> str:
            """Render one refusal ledger's count, or say the count is UNAVAILABLE.

            Factored out (SOFT-2399) because there are now TWO ledgers to surface and the
            never-report-zero discipline below has to hold for each independently — a shared
            try/except would let one ledger's failure hide the other's real count.
            """
            try:
                # `getattr` INSIDE the guard, deliberately. Taking a bound method as a parameter
                # evaluated the attribute at the call site, outside this try — so a registry
                # missing the method raised past it, reddened the row, and threw away the
                # "N personas" count entirely. The sibling `_count_quarantined` calls
                # `reg.list_quarantined()` inside its own try for exactly this reason and says so.
                n = len(getattr(reg, method)())
            except Exception as exc:  # noqa: BLE001 — surfacing must never break doctor
                # Deliberately NOT `n = 0`. Zero is not a neutral fallback here: it renders the
                # row byte-identical to a clean load, so the one mechanism whose job is to say
                # "something was dropped" would fail by asserting "nothing was dropped". Report
                # the gap instead, on the row itself. `ok` is untouched, so doctor still never
                # reds — which now holds for the attribute lookup too, not just the call.
                #
                # Rendering the exception is itself guarded: a broken or hostile ``__str__``
                # would otherwise escape this handler, hit the outer one, and turn the row RED
                # over a diagnostic. A recovery path that can fail is not a recovery path.
                try:
                    rendered = f"{type(exc).__name__}: {exc}"
                except Exception:  # noqa: BLE001 — an unprintable exception must still be reported
                    rendered = "unrenderable exception"
                return f", {kind} refusal count UNAVAILABLE ({rendered})"
            return f", {n} refused ({kind})" if n else ""

        # Two distinct refusal ledgers, deliberately reported separately — they answer different
        # operator questions. A collision means "you shipped two personas with one name"; an
        # authored-root refusal means "this file will never load, stop editing it" (SOFT-2399).
        # Collapsing them into one number would send someone debugging a refused manifest to
        # look for a name clash that does not exist.
        detail += _refusal_fragment("list_collisions", "name collision/reserved")
        detail += _refusal_fragment("list_refused_roots", "authored root — never loaded")
        # F1 (SOFT-2399): report the flag-ON posture UNCONDITIONALLY. Everything above reports
        # refusals, so with authoring enabled both ledgers are empty and the row was byte-identical
        # between "bundled-only, secure" and "authored personas loading with declared authority".
        # The dangerous state was the silent one. Own guard so a raising property cannot cost the
        # row its count, and report-only like its neighbours.
        try:
            # `reg.config`, not a fresh ScigentConfig: this must report the posture the registry
            # ACTUALLY loaded under, which is what an operator is trying to explain.
            if reg.config.authored_personas_enabled:
                detail += f", authored lane OPEN ({reg.config.agents_authoring_env}=1)"
        except Exception as exc:  # noqa: BLE001 — a diagnostic must never break doctor
            try:
                rendered = f"{type(exc).__name__}: {exc}"
            except Exception:  # noqa: BLE001
                rendered = "unrenderable exception"
            detail += f", authored-lane state UNAVAILABLE ({rendered})"
        out.append(CheckResult(name="agents_registry", ok=bool(agents), detail=detail))
        _count_quarantined(reg, "agents")
    except Exception as exc:  # noqa: BLE001
        out.append(CheckResult(name="agents_registry", ok=False, detail=str(exc)))

    # Tool inventory health (a1, SOFT-1580) — REPORT-ONLY + manifest-only (never resolves an impl, so
    # doctor stays fast and never imports the bio stack). The taxonomy-closed / totality / count-drift
    # invariants are HARD-gated by the test suite; here we only surface them, so doctor never flips red.
    try:
        from collections import Counter

        from scigent.tools.inventory import CATEGORY_TO_FAMILY, EXPECTED_TOOL_COUNT, bundled_manifests
        from scigent.tools.registry import get_tools_registry

        manifests = bundled_manifests(get_tools_registry())  # manifest-only; never resolves an impl
        unmapped = sorted({m.category for m in manifests if m.category not in CATEGORY_TO_FAMILY})
        fams = Counter(CATEGORY_TO_FAMILY[m.category] for m in manifests if m.category not in unmapped)
        n = len(manifests)
        if unmapped:
            detail = f"{n} tools; UNMAPPED categories: {unmapped} (add to CATEGORY_TO_FAMILY)"
        else:
            fam_str = ", ".join(f"{k}={v}" for k, v in sorted(fams.items()))
            drift = "" if n == EXPECTED_TOOL_COUNT else f" (EXPECTED_TOOL_COUNT={EXPECTED_TOOL_COUNT} — bump it)"
            detail = f"{n} tools, families: {fam_str}{drift}"
        out.append(CheckResult(name="tool_inventory", ok=True, detail=detail))
    except Exception as exc:  # noqa: BLE001 — inventory health must never break doctor
        out.append(CheckResult(name="tool_inventory", ok=True, detail=f"unavailable: {exc}"))

    # extension_guard quarantine summary (d2.6, SOFT-1307) — REPORT-ONLY: a quarantine
    # is the guard working as designed (a critical authored extension was refused at
    # load), NOT a failure, so ok stays True and the row is NOT in run_doctor's required
    # set — it must never flip doctor red (LOCKED decision #6). It just reports the count.
    total = sum(n for _, n in q_counts)
    parts = ", ".join(f"{label}:{n}" for label, n in q_counts)
    detail = f"{total} quarantined" + (f" ({parts})" if q_counts else "")
    out.append(CheckResult(name="extension_guard", ok=True, detail=detail))
    return out


def _check_datasets() -> CheckResult:
    """Report the bundled dataset catalog (SOFT-2061 / E-REG.1) — REPORT-ONLY, NOT in `required`.

    Never stats an external mount — a dead network/FUSE mount can hang past doctor's budget — so
    manifest reachability is probed only for in-repo (package-relative) manifests; mount-backed
    datasets are catalogued but their reachability is a live concern, not default doctor. Any error
    degrades to ``ok=True`` so a broken catalog never flips doctor red.
    """
    try:
        import scigent.datasets as _datasets

        entries = _datasets.get_dataset_catalog().list_all()
        names = sorted({e.name for e in entries})
        in_repo = [e for e in entries if e.is_local]
        present = sorted({e.name for e in in_repo if _datasets.is_reachable(e.manifest_uri)})
        detail = f"{len(names)} catalogued ({', '.join(names)})"
        if in_repo:
            detail += f"; in-repo manifests present: {', '.join(present) or 'none'}"
        return CheckResult(name="datasets", ok=True, detail=detail)
    except Exception as exc:  # noqa: BLE001 — catalog health must never break doctor
        return CheckResult(name="datasets", ok=True, detail=f"unavailable: {exc}")


def _check_sessions() -> CheckResult:
    """Verify the live-activity fleet-view wiring exists (obs4, SOFT-1709) — cheaply.

    Report-only + heavyweight-free: it reads the module-singleton ``live_span_index`` and confirms
    the gateway exposes ``live_activity``, but must NOT construct a full ``ScigentGateway`` (that starts
    the JobSupervisor thread — far too slow for doctor). Stays well under a second.
    """
    try:
        from scigent.gateway.runner import ScigentGateway
        from scigent.kernel.activity import live_span_index

        n = len(live_span_index.snapshot())
        # Explicit guard rather than a bare `assert` (stripped under `python -O`, which would
        # let a removed `live_activity` slip through as ok=True). Review nit, SOFT-1709.
        if not hasattr(ScigentGateway, "live_activity"):
            return CheckResult(name="sessions", ok=False, detail="ScigentGateway.live_activity missing")
        return CheckResult(name="sessions", ok=True, detail=f"live_activity wired; {n} span(s) tracked")
    except Exception as exc:  # noqa: BLE001 — surface wiring breakage without aborting doctor
        return CheckResult(name="sessions", ok=False, detail=f"{type(exc).__name__}: {exc}")


def _check_telemetry_delivery() -> CheckResult:
    """Surface silently-dropped observability span batches (SOFT-1970) — advisory.

    Report-only + heavyweight-free: it reads the module-singleton ``delivery_health`` and
    reports the delivery gap between spans handed to a sink and spans that never made it —
    a WARNING-level export loss, NOT a durable-state failure. It is NOT in run_doctor's
    ``required`` set, so a drop must never flip doctor red. Any read error is swallowed and
    reported as ok=True (advisory checks never abort doctor).
    """
    try:
        from scigent.telemetry.delivery import delivery_health

        snap = delivery_health.snapshot()
        dropped_total = snap["dropped_total"]
        finished = snap["finished"]
        if dropped_total == 0:
            detail = (
                f"no span drops; {finished} span(s) handed to sink"
                if finished
                else "no span drops; no spans exported yet"
            )
            return CheckResult(name="telemetry_delivery", ok=True, detail=detail)
        drop_events = snap["drop_events"]
        reasons = "; ".join(f"{r}={n}" for r, n in sorted(snap["drops_by_reason"].items()))
        return CheckResult(
            name="telemetry_delivery",
            ok=False,
            detail=(
                f"{dropped_total} span(s) DROPPED across {drop_events} batch(es) ({reasons}) "
                f"— missing from observability backend; {finished} finished"
            ),
        )
    except Exception as exc:  # noqa: BLE001 — advisory; a read error must never fail doctor
        return CheckResult(name="telemetry_delivery", ok=True, detail=f"check unavailable: {type(exc).__name__}: {exc}")


def _check_openai_key_env(cfg: ScigentConfig) -> CheckResult:
    """Advisory: the embeddings key. No model role uses an API key (X1); only ``ModelRouter.embed`` does."""
    key = os.environ.get(cfg.openai_key_env, "")
    if not key:
        return CheckResult(
            name="openai_key_env", ok=False, detail=f"{cfg.openai_key_env} not set — embeddings unavailable"
        )
    return CheckResult(name="openai_key_env", ok=True, detail=f"set ({len(key)} chars)")


def _check_model_api_keys(cfg: ScigentConfig) -> CheckResult | None:
    """Advisory: metered model-API keys. ``None`` when there is nothing to report.

    A key whose provider is opted in (``role_providers``) is reported as in use for its role(s) —
    presence and length only, never the value. Any other model key present in the environment or the
    home env file is reported as unused (retired: subscription only)."""
    from scigent.credentials.org_config import opted_in_model_api_keys, retired_model_api_keys

    try:
        file_values = load_env_file(cfg)
    except Exception:  # noqa: BLE001 — a diagnostic must never break doctor
        file_values = {}
    role_providers = _effective_role_providers(cfg, file_values)
    parts: list[str] = []
    ok = True
    for key, roles in sorted(opted_in_model_api_keys(role_providers).items()):
        value = os.environ.get(key, "").strip()
        if value:
            parts.append(f"{key} in use for role(s) {', '.join(roles)} (set, {len(value)} chars)")
        else:
            ok = False
            parts.append(f"{key} not set — role(s) {', '.join(roles)} stay on the worker provider")
    try:
        from scigent.worktree import nearest_env_file, read_env_file

        nearest = nearest_env_file()
        walked_up = (
            read_env_file(nearest) if nearest is not None and nearest.resolve() != env_file_path(cfg).resolve() else {}
        )
    except Exception:  # noqa: BLE001 — a diagnostic must never break doctor
        nearest, walked_up = None, {}
    opted = opted_in_model_api_keys(role_providers)
    ignored = sorted(k for k in walked_up if k.strip().upper() in opted)
    if ignored:
        parts.append(f"IGNORED from walked-up {nearest} (home .env or shell only): {', '.join(ignored)}")
    unused = sorted(
        k for k in retired_model_api_keys(role_providers) if os.environ.get(k, "").strip() or file_values.get(k)
    )
    if unused:
        parts.append(f"not used by SCIGENT (subscription only; opt in via {ROLE_PROVIDERS_ENV}): {', '.join(unused)}")
    if not parts:
        return None
    return CheckResult(name="model_api_keys", ok=ok, detail="; ".join(parts))


def run_doctor(*, ping_providers: bool = False) -> int:
    """Print a health report. Returns 0 if all required checks pass.

    ``ping_providers`` is accepted for CLI compatibility and does nothing: the metered provider pings
    were removed with X1. The model provider is always checked through the provider contract
    (``worker_provider`` row), which never makes a model call.
    """
    del ping_providers
    cfg = ScigentConfig.from_env()
    apply_env_file_to_environ(cfg)

    checks: list[CheckResult] = []
    checks.append(_check_python())
    for dep in ("claude_agent_sdk", "openai", "pydantic", "httpx", "rich", "typer", "yaml", "psutil"):
        checks.append(_check_dep(dep))
    checks.append(_check_env_file())
    checks.append(_check_worktree_isolation())  # advisory, NOT in `required`
    checks.append(_check_worker_provider(cfg))
    checks.append(_check_openai_key_env(cfg))  # advisory (embeddings), NOT in `required`
    model_keys = _check_model_api_keys(cfg)  # advisory, NOT in `required`; only when there is one to report
    if model_keys is not None:
        checks.append(model_keys)
    checks.append(_check_role(cfg))
    checks.append(_check_system_profile(cfg))  # advisory, NOT in `required`
    checks.append(_check_auth_mode())  # advisory, NOT in `required`
    checks.append(_check_state_db())
    checks.append(_check_pth_not_hidden())
    checks.append(_check_sessions())
    checks.append(_check_claude_sdk_traceparent())  # obs2b / SOFT-1716 — advisory, NOT in `required`
    retired_dd = _check_retired_datadog_env()  # advisory, NOT in `required`; only when DD_* is set
    if retired_dd is not None:
        checks.append(retired_dd)
    checks.append(_check_telemetry_delivery())  # SOFT-1970 — advisory span-drop surface, NOT in `required`
    checks.extend(_check_registries())
    checks.append(_check_datasets())  # SOFT-2061 / E-REG.1 — report-only, NOT in `required`

    table = Table(title="scigent doctor", show_lines=False)
    table.add_column("check", style="bold")
    table.add_column("status", justify="center")
    table.add_column("detail")
    for c in checks:
        table.add_row(c.name, c.icon, c.detail)
    console.print(table)

    # Required checks: env_file is optional (creds can come from shell env too).
    required = {
        "python",
        "pydantic",
        "httpx",
        "rich",
        "typer",
        "worker_provider",
        "state_db",
        "tools_registry",
    }
    failed = [c for c in checks if c.name in required and not c.ok]
    if failed:
        console.print(f"\n[red]✗ {len(failed)} required checks failed[/red]")
        if any(c.name == "worker_provider" for c in failed):
            console.print("  → sign in to the model provider, then run [bold]scigent init[/bold] to recheck")
        if any(c.name == "env_file" for c in failed):
            console.print("  → run [bold]scigent init[/bold] to create the env file")
        return 1
    console.print("\n[green]✓ all required checks passed[/green]")
    return 0


# ---------- module-level auto-load ----------


def maybe_autoload_env() -> None:
    """Best-effort env autoload + org-config hydration. Called by ``cli.py`` at startup.

    Two local ``.env`` sources, ``setdefault`` semantics (never overrides an already-set var):
      1. The nearest ``.env`` walking CWD -> filesystem root. This lets a per-worktree
         ``.env`` (carrying ``SCIGENT_HOME``, ``SCIGENT_DB_NAME``, keys) be picked up no matter
         where the worktree lives or which subdir you run from — resolved BEFORE
         ``SCIGENT_HOME`` is read, so a ``.env`` may set its own home.
         Skipped entirely when :data:`LAUNCHER_OWNED_ENV` is set (desktop launcher).
      2. ``<SCIGENT_HOME>/.env`` (home resolved from step 1 if it set ``SCIGENT_HOME``).

    Both sources drop keys an env file may not set (:func:`env_file_key_denied`); the walk-up
    additionally may not route the DB or point the home/vault outside the trusted home roots
    (:func:`walkup_env_key_denied`).

    Then the **org config store** (SOFT-2190): when ``SCIGENT_CONFIG_SSM_ENV`` is set,
    :func:`scigent.credentials.org_config.hydrate_environ` fetches ``/scigent/<env>`` and
    dereferences secret pointers into ``os.environ`` — so a fresh CLI / job
    starts fully configured with zero manual export. This runs **outside** the
    best-effort ``try`` below on purpose: an opted-in-but-unreachable store raises
    :class:`~scigent.credentials.org_config.ConfigHydrationError` and must abort the boot
    loudly, not be swallowed into a silently half-configured process. When not opted in
    it is a total no-op (no AWS I/O), so ``import scigent`` stays free of network calls.
    """
    try:
        # Under the desktop launcher the environment is owned (child_env + chdir to SCIGENT_HOME):
        # never let a ``.env`` in the CWD or any parent of it fill gaps there.
        walked: set[str] = set()
        if not os.environ.get(LAUNCHER_OWNED_ENV, "").strip():
            walked = _autoload_nearest_env()
        apply_env_file_to_environ()
        _drop_walked_up_opted_model_keys(walked)
    except Exception:  # noqa: BLE001 — never fail startup over env-file parsing
        pass

    # Deliberately outside the bare-except: fatal org-config failures must propagate.
    from scigent.credentials.org_config import hydrate_environ

    hydrate_environ()


def _drop_walked_up_opted_model_keys(walked: set[str]) -> None:
    """A model-API key for an opted-in provider (``role_providers``) is live — it bills — so it may come
    only from ``<SCIGENT_HOME>/.env`` or the shell, never a walked-up CWD ``.env``.

    ``walked`` is the keys the walk-up actually set. Each such opted-in key is removed again and refilled
    from the home env file when that file has it. The opt-in itself cannot come from the walk-up
    (``SCIGENT_ROLE_PROVIDERS`` is in :data:`WALKUP_ENV_DENYLIST`), so reading it from ``os.environ``
    here sees only the shell or the home file."""
    if not walked:
        return
    from scigent.credentials.org_config import opted_in_model_api_keys

    role_providers = parse_role_providers(os.environ.get(ROLE_PROVIDERS_ENV, ""))
    opted = opted_in_model_api_keys(role_providers).keys()
    # Exact keys the walk-up set (upper-cased match: Windows env names are case-insensitive). No
    # ``export`` normalisation: the walk-up stores such a line under its literal name, so normalising
    # here could pop a SHELL value it never touched.
    drop = sorted(k for k in walked if k.upper() in opted)
    if not drop:
        return
    home_values = {k.strip().upper(): v for k, v in load_env_file().items()}
    for key in drop:
        os.environ.pop(key, None)
        logger.warning(
            "ignoring %r from a walked-up .env — a key for an opted-in model provider is accepted only from "
            "<SCIGENT_HOME>/.env or the shell.",
            key,
        )
        if home_values.get(key.upper(), "").strip():
            os.environ[key.upper()] = home_values[key.upper()]


def _autoload_nearest_env() -> set[str]:
    """Merge the first ``.env`` found walking CWD -> root into ``os.environ`` (setdefault).

    Returns the keys it actually set (a key already present is left alone and not returned)."""
    set_keys: set[str] = set()
    here = Path.cwd().resolve()
    for base in (here, *here.parents):
        candidate = base / ENV_FILE_NAME
        if not candidate.exists():
            continue
        for line in candidate.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            key = k.strip()
            # SOFT-2399: a capability flag must not be settable by a file inside the agent's
            # write reach. `continue`, never `break`/`return` — a denied key must not stop the
            # rest of the file loading, or listing it above SCIGENT_HOME would silently change
            # which home the process uses. The walk-up also may not route the DB or move the home
            # outside the trusted roots (:func:`walkup_env_key_denied`).
            if walkup_env_key_denied(key, v):
                logger.warning(
                    "ignoring %r from %s — this key is accepted only from a real process "
                    "environment (SOFT-2399). Export it in your shell instead.",
                    key,
                    candidate,
                )
                continue
            # Strip surrounding quotes to match load_env_file()/dotenv — write_env_file quotes
            # any value with special chars (API keys, DB passwords), so a naive v.strip() would
            # load them WITH literal quotes and corrupt every quoted secret in a per-worktree .env.
            if key not in os.environ:
                os.environ[key] = v.strip().strip("'\"")
                set_keys.add(key)
        return set_keys
    return set_keys
