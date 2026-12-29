"""Credential resolution — env-backed, with an org layer hydrated at startup.

No model role resolves a key here (X1: subscription only — the model provider authenticates
through its own login). These resolvers serve the tool credentials (Tavily, PaperClip, Linear).

The full spec (Plan 01 Task 1.9) is user > project > org > env precedence with
audit logging to ``credential_audit``. The **org** tier is now live: when a process
opts in via ``SCIGENT_CONFIG_SSM_ENV``, :func:`scigent.credentials.org_config.hydrate_environ`
(run from :func:`scigent.onboarding.maybe_autoload_env` at startup) fetches the SSM
``/scigent/<env>`` store and populates ``os.environ`` — including a key
(``IBM_RXN_API_KEY``) that has no resolver here and is read straight from the
environment by its consumer. So these resolvers stay a thin
``os.environ`` read: the org values are already present by the time they run, and an
explicit shell value still wins (blank-aware fill). The user/project tiers and audit
logging remain future work; the public signatures match the eventual spec so callers
won't change when the vault lands.
"""

from __future__ import annotations

import os

from scigent.config import ScigentConfig


class CredentialNotFound(RuntimeError):
    """Raised when a required credential is absent from every resolution layer."""


_PAPERCLIP_CREDENTIAL_ID = "PAPERCLIP_API_KEY"


def effective_credential_env_name(credential_id: str, config: ScigentConfig | None = None) -> str:
    """Map canonical credential metadata to the operator-configured environment name.

    PaperClip is the only credential whose canonical manifest id can be redirected by
    configuration. Other identifiers retain their literal environment-name semantics.
    """
    cfg = config or ScigentConfig.from_env()
    if credential_id == _PAPERCLIP_CREDENTIAL_ID:
        return cfg.paperclip_key_env
    return credential_id


def resolve_tavily_key(
    *,
    user_id: str = "local",
    project_id: str = "default",
    config: ScigentConfig | None = None,
) -> str:
    """Resolve the Tavily API key for the web_search/web_fetch tools (env-only MVP)."""
    cfg = config or ScigentConfig.from_env()
    key = os.environ.get(cfg.tavily_key_env)
    if not key:
        raise CredentialNotFound(
            f"No Tavily key in env (${cfg.tavily_key_env}). "
            "web_search/web_fetch require it; set the env var or add it to ~/.scigent/.env."
        )
    return key


def resolve_paperclip_key(
    *,
    user_id: str = "local",
    project_id: str = "default",
    config: ScigentConfig | None = None,
) -> str:
    """Resolve the PaperClip API key for the paperclip_* literature tools (env-only MVP)."""
    cfg = config or ScigentConfig.from_env()
    effective_name = effective_credential_env_name(_PAPERCLIP_CREDENTIAL_ID, cfg)
    try:
        key = os.environ.get(effective_name)
    except (OSError, TypeError, ValueError):
        key = None
    if not key:
        raise CredentialNotFound(
            f"No PaperClip key in env (${effective_name}). "
            "The paperclip_* tools require it; set the env var or add it to ~/.scigent/.env."
        )
    return key


def resolve_linear_key(
    *,
    user_id: str = "local",
    project_id: str = "default",
    config: ScigentConfig | None = None,
) -> str:
    """Resolve the Linear API key for ``linear_file_issue`` (env-only MVP).

    Deliberately ``.strip()``s, unlike its siblings above (bare ``if not key``): AC4 for
    SOFT-2861 says "missing **or blank**", and a whitespace-only value is truthy under a bare
    check. The org-config layer already treats a whitespace value as unset
    (``org_config._fill``), so stripping here makes this resolver agree with the layer that
    populates it rather than with its own siblings.
    """
    cfg = config or ScigentConfig.from_env()
    key = (os.environ.get(cfg.linear_key_env) or "").strip()
    if not key:
        raise CredentialNotFound(
            f"No Linear key in env (${cfg.linear_key_env}). "
            "linear_file_issue requires it; set the env var or add it to ~/.scigent/.env."
        )
    return key
