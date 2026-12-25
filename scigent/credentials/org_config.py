"""Org config store — SSM ``/scigent/<env>`` + Secrets Manager pointer resolution (SOFT-2190).

This realises the **org** tier of the documented ``user > project > org > env``
credential precedence (see :mod:`scigent.credentials.resolve`). The org source of truth
is the SSM Parameter Store ``/scigent/{local,dev,prod}`` provisioned by terraform
(SOFT-2112). At process start :func:`hydrate_environ` fetches that config and
dereferences the secret *pointers* into ``os.environ`` — so a fresh CLI / server
process starts fully configured with **zero manual export** and **no secret ever written
to disk**.

Why ``os.environ`` and not a per-resolver hook: one of the secret keys
(``IBM_RXN_API_KEY``) has no ``resolve_*`` wrapper — it is read straight from the
environment by its consumer. Populating ``os.environ`` is the only injection point that
reaches every secret key plus the literal config values without touching dozens of call sites.

Keys of the removed Datadog sink (``DD_*`` / ``DATADOG_*``, including the old ``DD_API_KEY``
pointer) may still be served by the store; they are skipped entirely — neither filled as a
literal nor dereferenced — so a stale store entry is inert. The same holds for the metered
model-API keys in :data:`RETIRED_MODEL_API_KEYS` (X1: subscription only — no model role uses an
API key, and planting one in ``os.environ`` could make a CLI worker bill per token).

Contract guaranteed by the infra (SOFT-2112):
  * ``ssm.get_parameters_by_path(Path="/scigent/<env>", Recursive=True)`` returns the
    whole config set for ``<env>``; region is pinned to ``us-west-2``.
  * Every parameter is a ``String``: a literal config value, or a **secret pointer**
    whose value is the *name* of a Secrets Manager secret under ``scigent/*``.
  * A pointer is dereferenced with ``get_secret_value(SecretId=<name>).SecretString``
    — a **bare string** (NOT JSON; contrast the RDS master secret in
    :mod:`scigent.state.credentials`).

Activation is opt-in via ``SCIGENT_CONFIG_SSM_ENV=<env>``; absent that, hydration is a
total no-op (no AWS I/O). ``SCIGENT_DISABLE_ORG_HYDRATION`` force-disables it (used by the
test suite so a developer's ``~/.scigent_v2/.env`` opt-in never triggers real AWS calls at
import).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from scigent.config import RETIRED_DATADOG_ENV_PREFIXES
from scigent.credentials._boto import make_client

logger = logging.getLogger(__name__)

# The store lives in us-west-2 and is region-pinned (SOFT-2112). We deliberately do NOT
# read AWS_REGION here — a stray shell ``AWS_REGION=us-east-1`` must not redirect the
# store lookup to an empty namespace.
SSM_REGION = "us-west-2"
SSM_PREFIX = "/scigent"

CONFIG_ENV_VAR = "SCIGENT_CONFIG_SSM_ENV"  # opt-in trigger; value is the env name (local|dev|prod)
DISABLE_ENV_VAR = "SCIGENT_DISABLE_ORG_HYDRATION"  # force-off (tests / offline)

# The secret-pointer keys (SOFT-2112; +LINEAR_API_KEY for SOFT-2861; the two web-auth secrets of
# SOFT-2913 left with the web platform; DD_API_KEY left with the Datadog sink). Every
# other SSM key is a literal config value used verbatim. Hardcoded because the
# deref logic must key off exactly this set — a value that merely looks like a
# secret name is still treated as a literal unless its key is here (missing a
# key here silently plants the *pointer string* into ``os.environ`` in place of
# the actual secret, which then trips downstream validators). Add here whenever scigent_config.tf adds a new pointer.
# NOTE: four of these are also the default of a ``ScigentConfig`` ``*_key_env`` field
# (openai/tavily/paperclip/linear). The others have no config field and are read from
# ``os.environ`` directly. ``ANTHROPIC_API_KEY`` left with X1 (see ``RETIRED_MODEL_API_KEYS``).
POINTER_KEYS = frozenset(
    {
        "OPENAI_API_KEY",
        "TAVILY_API_KEY",
        "PAPERCLIP_API_KEY",
        "IBM_RXN_API_KEY",
        "LINEAR_API_KEY",
    }
)


# X1 (subscription only): metered model-API keys the store may still serve. Dropped before either pass,
# like the retired Datadog keys: never filled as a literal, never dereferenced. Leaving one in
# ``POINTER_KEYS`` would put a live API key into every process; dropping it from ``POINTER_KEYS`` alone
# would plant the pointer STRING as the key's value.
#
# Owner decision 2026-12-24 (opt-in API keys): the org store keeps dropping all of them, but LOCALLY a key
# whose provider the user opted into via ``config.role_providers`` is no longer retired — it may live in
# ``<SCIGENT_HOME>/.env`` (never a walked-up CWD ``.env``: ``scigent.onboarding.walkup_env_key_denied``),
# doctor reports it as in use for its role(s), and ``scigent init --env`` keeps it. Each key is mapped
# to the registry provider name that reads it; a key for a provider NOT opted in stays retired.
MODEL_API_KEY_PROVIDERS: dict[str, str] = {
    "ANTHROPIC_API_KEY": "anthropic",
    "XAI_API_KEY": "grok",
    "SCIGENT_DEEPSEEK_API_KEY": "deepseek",
}
RETIRED_MODEL_API_KEYS = frozenset(MODEL_API_KEY_PROVIDERS)


def opted_in_model_api_keys(role_providers: Mapping[str, str] | None) -> dict[str, tuple[str, ...]]:
    """``{key: (role, ...)}`` for each model-API key whose provider ``role_providers`` opts into.

    ``role_providers`` is ``config.role_providers`` (``{role: provider}``). Only the selection is read
    here — whether the key is exported is the caller's question; no value is ever touched."""
    roles_by_provider: dict[str, list[str]] = {}
    for role, provider in (role_providers or {}).items():
        roles_by_provider.setdefault(provider, []).append(role)
    return {
        key: tuple(sorted(roles_by_provider[provider]))
        for key, provider in MODEL_API_KEY_PROVIDERS.items()
        if provider in roles_by_provider
    }


def retired_model_api_keys(role_providers: Mapping[str, str] | None) -> frozenset[str]:
    """The model-API keys still retired locally: those whose provider is NOT opted in."""
    return RETIRED_MODEL_API_KEYS - opted_in_model_api_keys(role_providers).keys()


class ConfigHydrationError(RuntimeError):
    """Raised when an opted-in process cannot load the org store at all.

    Only raised when ``SCIGENT_CONFIG_SSM_ENV`` is set — an explicit "I require the store"
    assertion. A required-but-unreachable store aborts the boot loudly rather than
    silently starting a half-configured process. Escapes ``maybe_autoload_env``'s
    best-effort ``except`` on purpose (see :func:`scigent.onboarding.maybe_autoload_env`).
    """


@dataclass
class HydrationResult:
    """Outcome of a :func:`hydrate_environ` call (for logging / tests)."""

    set_keys: list[str] = field(default_factory=list)  # keys written to os.environ
    unresolved_pointers: list[str] = field(default_factory=list)  # pointers whose secret was empty
    skipped: bool = True  # True when hydration did not run (no opt-in / disabled / already done)


_hydrated = False


def _reset_hydration_for_tests() -> None:
    """Re-arm the once-per-process guard. Test-only (mirrors state.db's reset hatch)."""
    global _hydrated
    _hydrated = False


def fetch_ssm_config(env: str) -> dict[str, str]:
    """Return all ``/scigent/<env>`` parameters as ``{last_path_segment: value}``.

    Returns ``{}`` on any failure (no boto3, no creds, network error) — the caller
    decides whether an empty result is fatal.
    """
    path = f"{SSM_PREFIX}/{env}"
    try:
        client = make_client("ssm", region=SSM_REGION)
    except ImportError as exc:
        logger.debug("SSM config skipped (no boto3): %s", exc)
        return {}

    from botocore.exceptions import BotoCoreError, ClientError

    out: dict[str, str] = {}
    try:
        paginator = client.get_paginator("get_parameters_by_path")
        for page in paginator.paginate(Path=path, Recursive=True):
            for param in page.get("Parameters", []):
                key = param["Name"].rsplit("/", 1)[-1]
                out[key] = param["Value"]
    except (BotoCoreError, ClientError) as exc:
        logger.debug("SSM get_parameters_by_path failed for %s: %s", path, exc)
        return {}
    return out


def _secret_string(client, name: str) -> str | None:
    """``GetSecretValue`` → bare ``SecretString`` using an already-built ``client``.

    Returns ``None`` when the secret is unpopulated (``ResourceNotFoundException`` — a
    pointer target ops has not filled yet). Raises on connection/credential errors so the
    caller can fail-fast. Returns the value **verbatim** (bare string, not JSON — contrast
    the RDS path). Split from :func:`dereference_secret` so :func:`hydrate_environ` can
    reuse ONE client across all pointers instead of rebuilding one per key.
    """
    from botocore.exceptions import ClientError

    try:
        return client.get_secret_value(SecretId=name)["SecretString"]
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in ("ResourceNotFoundException", "InvalidRequestException"):
            return None  # secret pointer exists but has no value yet — reported, not fatal
        raise  # AccessDenied / throttle / other → let the caller fail loud


def dereference_secret(name: str) -> str | None:
    """Return the bare-string ``SecretString`` for a ``scigent/*`` secret name.

    Standalone wrapper (builds its own client) for callers/tests resolving a single
    pointer; :func:`hydrate_environ` uses :func:`_secret_string` with a shared client.
    Returns ``None`` when the secret is unpopulated; raises on connection/credential errors.
    """
    if not name:
        return None
    client = make_client("secretsmanager", region=SSM_REGION)  # ImportError propagates (opted-in path)
    return _secret_string(client, name)


def _fill(key: str, value: str) -> bool:
    """Blank-aware fill: set ``os.environ[key]`` only if currently unset/blank and value non-empty.

    Mirrors :func:`scigent.onboarding.apply_env_file_to_environ` — an explicit non-empty
    shell value wins; a blank/whitespace value is treated as unset. Never assigns an
    empty value. Returns True iff it set the key.
    """
    if value and not os.environ.get(key, "").strip():
        os.environ[key] = value
        return True
    return False


def hydrate_environ() -> HydrationResult:
    """Populate ``os.environ`` from the org store when opted in. Idempotent per process.

    No-op (no AWS I/O) unless ``SCIGENT_CONFIG_SSM_ENV`` is set and
    ``SCIGENT_DISABLE_ORG_HYDRATION`` is not. Fetches ``/scigent/<env>``, fills literal config
    keys, then dereferences the secret pointers — each with blank-aware precedence so an
    explicit shell value always wins. Raises :class:`ConfigHydrationError` when the store
    is unreachable while opted in.
    """
    global _hydrated
    result = HydrationResult()
    if os.environ.get(DISABLE_ENV_VAR):
        return result
    env = os.environ.get(CONFIG_ENV_VAR, "").strip()
    if not env:
        return result
    if _hydrated:
        return result

    result.skipped = False

    config = fetch_ssm_config(env)
    if not config:
        raise ConfigHydrationError(
            f"{CONFIG_ENV_VAR}={env} is set but the org config store {SSM_PREFIX}/{env} "
            f"returned no parameters — check that boto3 is installed and that AWS credentials / "
            f"IAM allow ssm:GetParametersByPath in region {SSM_REGION}."
        )

    # Retired Datadog keys and metered model-API keys are dropped before either pass (see module docstring).
    retired = sorted(k for k in config if k.startswith(RETIRED_DATADOG_ENV_PREFIXES) or k in RETIRED_MODEL_API_KEYS)
    if retired:
        logger.debug("org config: ignoring retired keys: %s", ", ".join(retired))
        config = {k: v for k, v in config.items() if k not in retired}

    # Literal config first (blank-aware fill).
    for key, value in config.items():
        if key in POINTER_KEYS:
            continue
        if _fill(key, value):
            result.set_keys.append(key)

    # Secret pointers → dereference, reusing ONE Secrets Manager client across all of them.
    # Fail-fast (loud) on a network/creds error at ANY index. The client is built lazily
    # (only if this env actually serves a pointer) and inside the try, so a build/ImportError
    # on an opted-in process surfaces as a loud ConfigHydrationError rather than a silent skip.
    sm_client = None
    for key in sorted(POINTER_KEYS):
        name = config.get(key)
        if not name:
            continue  # this env legitimately does not serve this pointer
        if os.environ.get(key, "").strip():
            continue  # explicit shell value wins — don't even call SM
        try:
            if sm_client is None:
                sm_client = make_client("secretsmanager", region=SSM_REGION)
            secret = _secret_string(sm_client, name)
        except Exception as exc:  # noqa: BLE001 — network/creds; abort remaining, fail loud
            raise ConfigHydrationError(
                f"could not dereference secret {name!r} for {key} from the org store: {exc}"
            ) from exc
        if secret:
            os.environ[key] = secret
            result.set_keys.append(key)
        else:
            result.unresolved_pointers.append(key)  # pointer set but secret unpopulated

    if result.unresolved_pointers:
        logger.warning(
            "org config: %d secret pointer(s) unresolved (unpopulated in Secrets Manager?): %s",
            len(result.unresolved_pointers),
            ", ".join(result.unresolved_pointers),
        )

    _hydrated = True
    return result
