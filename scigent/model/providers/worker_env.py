"""Worker subprocess environment allowlist (d4 — env scrub + Claude Code OAuth; MD-3).

The Claude Code worker is a subprocess. The SDK *merges* the ``env=`` we pass over the
inherited ``os.environ`` (``{**os.environ, **options.env}`` in ``claude_agent_sdk``
``subprocess_cli``) — it does NOT replace it. So *omitting* a var does not remove an inherited
one. This module is therefore a true **allowlist with shadowing**: every name present in the
source env is either forwarded (explicitly allowlisted) or set to ``''`` (shadowed), so the
merge cannot re-inject anything that is not on the list. It is the **single source of truth**
(spec §5) that constructs the worker env — d1 and d6 call it, neither re-implements the env
dict. The same dict is also used as a *complete* replacement env (the kernel's own Bash child,
``write_tools``), where the shadows are simply empty vars.

Policy:
- Forward a fixed, named set of benign OS / locale / proxy / interpreter vars
  (:data:`_ALLOWED_EXACT`, plus the ``LC_*`` locale family). Names are matched
  case-insensitively (Windows env names are case-insensitive: ``SystemRoot``).
- Proxy URLs (``HTTP_PROXY``/``HTTPS_PROXY``/``ALL_PROXY``, any case) are forwarded with any
  ``user:pass@`` userinfo STRIPPED (:func:`_strip_proxy_userinfo`); the credential never leaves.
- Forward a SHORT named list of ``SCIGENT_*`` vars (:data:`_ALLOWED_SCIGENT`). There is no
  ``SCIGENT_`` prefix passthrough: ``SCIGENT_DATABASE_URL``, ``SCIGENT_DB_PASSWORD`` and every
  other ``SCIGENT_*`` knob are shadowed. The CLI worker reads no ``SCIGENT_*`` var itself
  (scigent's MCP servers run in-process host-side via ``create_sdk_mcp_server``).
- Operator escape hatch: ``SCIGENT_WORKER_ENV_PASSTHROUGH`` (:data:`PASSTHROUGH_ENV_NAME`) is a
  comma-separated list of extra names to forward verbatim (e.g. a site toolchain var such as
  ``PYTHONPATH`` or ``SLURM_JOB_ID``). Names with a credential shape (:func:`_is_denied_shape`)
  are refused with a warning and stay shadowed; the list var itself is shadowed.
- Forward at most one credential: ``CLAUDE_CODE_OAUTH_TOKEN`` when present (the worker bills
  the Claude Code **subscription**). ``ANTHROPIC_API_KEY`` is ALWAYS shadowed: subscription
  only, so a metered key never reaches the worker. Without a token the CLI uses its
  ``claude login`` credentials.
- **Shadow everything else to ``''``** — ``PGPASSWORD``/``PG*``, ``DATABASE_URL``, ``AWS_*``,
  ``*_PAT``, ``OTEL_EXPORTER_OTLP_HEADERS``, ``ANTHROPIC_AUTH_TOKEN``, arbitrary unknown vars.
  ``ANTHROPIC_BASE_URL`` (where the credential goes) is forwarded (:data:`_ALLOWED_ENDPOINT`).
- Caller ``overrides`` (e.g. the provider's per-session ``ARTIFACT_DIR``) are merged last,
  unconditionally.

Invariant (time of check): the env is a snapshot of the source env at build time, while the SDK
reads ``os.environ`` again at ``connect()``. A var ADDED to ``os.environ`` in between is neither
listed nor shadowed and would reach the CLI. All host env hydration (org config secrets,
onboarding) must therefore finish before the first worker is built. The kernel's own Bash child
(:func:`build_kernel_shell_env`) builds its complete env per command, so it has no such gap.

``build_worker_env`` is the generic scrub. The Claude Code CLI worker additionally gets
:func:`build_claude_worker_env` (plan Phase 0.3/0.5), which layers on top of it:

- a fixed **hermetic** set (no nonessential traffic, no claude.ai connectors, no title side
  call, no auto-memory / CLAUDE.md discovery, no built-in agents, ...);
- inherited ``CLAUDE_*`` / ``CLAUDECODE`` / ``MCP_CONNECTION_NONBLOCKING`` vars stay shadowed
  (a scigent launched from inside Claude Code / VS Code otherwise hands the worker the outer
  session's id, messaging socket, ...), except the OAuth token, ``CLAUDE_CODE_GIT_BASH_PATH``
  (Windows Git Bash location, a path) and the SDK-owned names
  (:data:`_SDK_OWNED`) that the SDK sets itself and an explicit ``''`` would break;
- the ``CLAUDE_CONFIG_DIR`` policy: a fixed scigent-owned dir **only** when token auth is
  active. With ``claude login`` credentials the default (or operator-set) dir is kept,
  because the credentials live there. ``os.environ`` is never modified.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger(__name__)

# Benign vars forwarded verbatim (matched case-insensitively against the upper-cased name).
_ALLOWED_EXACT: frozenset[str] = frozenset(
    {
        # POSIX basics
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "LANG",
        "LANGUAGE",
        "TERM",
        "COLORTERM",
        "TZ",
        "TMPDIR",
        "TEMP",
        "TMP",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "XDG_RUNTIME_DIR",
        # Windows: node / python / cmd break without these
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "OS",
        "USERNAME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "ALLUSERSPROFILE",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "COMMONPROGRAMW6432",
        "PSMODULEPATH",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        # Network egress: the CLI must reach the API through a corporate proxy / custom CA.
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "NODE_EXTRA_CA_CERTS",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        # The analysis interpreter the worker's Bash runs
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
        "CONDA_DEFAULT_ENV",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        # Non-secret scientific toolchain locations / tuning the worker's Bash analyses rely on.
        # Anything site-specific beyond these goes through SCIGENT_WORKER_ENV_PASSTHROUGH.
        "JAVA_HOME",
        "R_HOME",
        "R_LIBS",
        "R_LIBS_USER",
        "R_LIBS_SITE",
        "PERL5LIB",
        "LD_LIBRARY_PATH",
        "CUDA_VISIBLE_DEVICES",
        "OMP_NUM_THREADS",
        "MODULEPATH",
        "LOADEDMODULES",
    }
)

# Proxy URLs: forwarded with ``user:pass@`` userinfo stripped (NO_PROXY is a host list, verbatim).
_PROXY_URL_NAMES: frozenset[str] = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"})

# Locale family (LC_ALL, LC_CTYPE, ...).
_ALLOWED_PREFIXES: tuple[str, ...] = ("LC_",)

# The SCIGENT_* vars a worker genuinely needs — each one named and justified; no prefix rule.
# - SCIGENT_HOME: the scigent home dir (worktree dev setups set it per worktree). Must be
#   FORWARDED, not shadowed: a present-but-empty value defeats ``os.environ.get(name, default)``
#   and scigent code in the worker's Bash would resolve a cwd-relative ``./TARASessions`` root.
#   A path, not a secret.
# - SCIGENT_ARTIFACTS_ROOT (SOFT-2643/2837): the per-user artifact ROOT. ``ARTIFACT_DIR`` (an
#   override) is the resolved leaf; scigent code run from the worker's Bash re-resolves a
#   session dir via ``ScigentConfig.from_env()`` -> ``resolve_artifact_dir`` and must land under
#   the same root as the host. A path, not a secret.
# Everything else SCIGENT_* (DB URL/password/host, vault, SSM, OTEL endpoint, provider keys,
# UI knobs) is host-side configuration the CLI never reads, and is shadowed.
_ALLOWED_SCIGENT: frozenset[str] = frozenset({"SCIGENT_HOME", "SCIGENT_ARTIFACTS_ROOT"})

#: Operator escape hatch: comma-separated extra names forwarded verbatim (credential shapes refused).
PASSTHROUGH_ENV_NAME = "SCIGENT_WORKER_ENV_PASSTHROUGH"

# Where the one forwarded credential is sent. Forwarded, not shadowed: an operator gateway and the
# test suite's mock / dead-endpoint safety net (tests/conftest.py) both rely on it, and shadowing
# it would silently point the worker at the public API instead. Not itself a secret; who may set
# it (e.g. a walked-up ``.env``) is the config loader's concern (CF-2), not this scrub's.
_ALLOWED_ENDPOINT: frozenset[str] = frozenset({"ANTHROPIC_BASE_URL"})

# OTEL: no ``OTEL_*`` var is forwarded from the source env. ``OTEL_EXPORTER_OTLP_HEADERS`` can
# carry exporter auth, and an omitted var would NOT be removed — the SDK merges ``options.env``
# over ``os.environ``, so an inherited value survives unless this module shadows it to ''.
# Every ``OTEL_*`` name present is therefore shadowed like any other unlisted var; the provider
# injects only the literal ``OTEL_SERVICE_NAME`` (a benign label) via ``overrides=``.

# The single credential we intentionally pass through.
_OAUTH_TOKEN_NAME = "CLAUDE_CODE_OAUTH_TOKEN"

# The metered-API key. Always shadowed to '' (subscription only): the worker never bills it.
_ANTHROPIC_KEY_NAME = "ANTHROPIC_API_KEY"

# A name is "secret" if it carries one of these tokens. Advisory (doctor leak-scan); the env
# policy itself no longer depends on it — unlisted names are shadowed regardless of shape.
_SECRET_RE = re.compile(r"(?:_|^)(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)S?(?:_|$)", re.IGNORECASE)


def is_secret_name(name: str) -> bool:
    """True if ``name`` looks like a credential — except the OAuth passthrough."""
    if name == _OAUTH_TOKEN_NAME:
        return False
    return bool(_SECRET_RE.search(name))


# Name shapes that may never be forwarded through the operator passthrough list (and that the
# built-in allowlist must never contain).
_DENIED_PREFIXES: tuple[str, ...] = ("PG", "AWS_", "OTEL_", "ANTHROPIC_", "CLAUDE", "SCIGENT_", "MCP_")
_DENIED_SUFFIXES: tuple[str, ...] = ("_PAT", "_HEADERS", "DATABASE_URL", "_DSN")


def _is_denied_shape(name: str) -> bool:
    """True if ``name`` looks like (or may carry) a credential, or belongs to a family this
    module curates itself; such names are never forwarded via :data:`PASSTHROUGH_ENV_NAME`."""
    upper = name.upper()
    return (
        upper == _OAUTH_TOKEN_NAME
        or is_secret_name(upper)
        or "AUTH" in upper
        or upper.startswith(_DENIED_PREFIXES)
        or upper.endswith(_DENIED_SUFFIXES)
    )


_warned: set[str] = set()


def _warn_once(key: str, message: str, *args: object) -> None:
    # Names only, never values. Once per process so a per-command env build does not spam.
    if key not in _warned:
        _warned.add(key)
        logger.warning(message, *args)


def _passthrough_names(src: Mapping[str, str]) -> frozenset[str]:
    raw = next((v for k, v in src.items() if k.upper() == PASSTHROUGH_ENV_NAME), "") or ""
    names: set[str] = set()
    for item in raw.split(","):
        name = item.strip().upper()
        if not name:
            continue
        if _is_denied_shape(name):
            _warn_once(f"refused:{name}", "%s: refusing credential-shaped name %s", PASSTHROUGH_ENV_NAME, name)
            continue
        names.add(name)
    return frozenset(names)


def _strip_proxy_userinfo(name: str, value: str) -> str:
    """``value`` with any ``user:pass@`` userinfo removed (scheme-less values handled too)."""
    if "@" not in value:
        return value
    has_scheme = "://" in value
    try:
        parts = urlsplit(value if has_scheme else "//" + value)
        netloc = parts.netloc
    except ValueError:
        _warn_once(f"proxy:{name}", "worker env: unparseable %s containing '@' shadowed", name)
        return ""
    if "@" not in netloc:
        return value
    rebuilt = urlunsplit(parts._replace(netloc=netloc.rpartition("@")[2]))
    if not has_scheme:
        rebuilt = rebuilt.removeprefix("//")
    _warn_once(f"proxy:{name}", "worker env: stripped credentials from %s before forwarding", name)
    return rebuilt


def _is_allowed(name: str) -> bool:
    upper = name.upper()
    return (
        upper in _ALLOWED_EXACT
        or upper in _ALLOWED_SCIGENT
        or upper in _ALLOWED_ENDPOINT
        or upper.startswith(_ALLOWED_PREFIXES)
    )


def build_worker_env(
    source_env: Mapping[str, str] | None = None,
    *,
    overrides: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Construct the fully-specified worker subprocess environment.

    Parameters
    ----------
    source_env:
        The environment to filter (defaults to ``os.environ``).
    overrides:
        Caller-supplied vars merged last and unconditionally (e.g. the provider's
        ``ARTIFACT_DIR``/``OTEL_SERVICE_NAME``).

    Returns
    -------
    dict[str, str]
        A new env dict with an entry for EVERY name in ``source_env``: allowlisted vars keep
        their value, the one credential is forwarded, everything else is ``''``; then
        overrides. Safe both as a complete subprocess env and as an overlay the SDK merges
        over ``os.environ`` (``{**os.environ, **env}``) — the shadows are what neutralize
        inherited values under that merge; omission would not.
    """
    src = os.environ if source_env is None else source_env
    out: dict[str, str] = {}
    passthrough = _passthrough_names(src)
    shadowed: list[str] = []

    for name, value in src.items():
        upper = name.upper()
        if name == _OAUTH_TOKEN_NAME:
            out[name] = value or ""  # the sole forwarded credential — bills the subscription
        elif name.upper() == _ANTHROPIC_KEY_NAME:
            # Subscription only: a metered key is never forwarded, token or not.
            out[name] = ""
        elif upper in _PROXY_URL_NAMES:
            out[name] = _strip_proxy_userinfo(upper, value)
        elif _is_allowed(name) or upper in passthrough:
            out[name] = value
        else:
            # Shadow, not omit: the SDK merge would otherwise hand the inherited value over.
            out[name] = ""
            if not is_secret_name(name):
                shadowed.append(name)

    if shadowed and logger.isEnabledFor(logging.DEBUG):
        # Names only: lets support see what a worker's Bash did not get (and add it via
        # SCIGENT_WORKER_ENV_PASSTHROUGH).
        logger.debug("worker env: shadowed %d unlisted var(s): %s", len(shadowed), ", ".join(sorted(shadowed)))

    if overrides:
        out.update(overrides)
    return out


# The names :func:`build_kernel_shell_env` always blanks: every credential the CLI worker might
# be handed. The kernel's own shell authenticates nothing.
_KERNEL_SHELL_BLANKED: tuple[str, ...] = (_OAUTH_TOKEN_NAME, _ANTHROPIC_KEY_NAME, "ANTHROPIC_AUTH_TOKEN")


def build_kernel_shell_env(source_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The COMPLETE env for the kernel's own Bash child (``write_tools``).

    :func:`build_worker_env`'s allowlist, but forwarding NO credential at all, so the model must
    not be able to ``echo $CLAUDE_CODE_OAUTH_TOKEN``. Built per command, so there is no
    time-of-check gap.
    """
    src = os.environ if source_env is None else source_env
    return build_worker_env(src, overrides=dict.fromkeys(_KERNEL_SHELL_BLANKED, ""))


# ---------------------------------------------------------------------------------------------
# Claude Code CLI worker env (plan Phase 0.3 / 0.5)
# ---------------------------------------------------------------------------------------------

#: Fixed vars every CLI worker gets (claude_process_internals.md §5 "hermetic env": ~23% less
#: private memory, ~32% less startup CPU). ``ENABLE_CLAUDEAI_MCP_SERVERS=false`` keeps the
#: account's claude.ai connectors out of the worker (security + a cache-busting startup race);
#: ``strict_mcp_config`` on the options is its partner for cwd ``.mcp.json`` files.
CLAUDE_WORKER_HERMETIC_ENV: Mapping[str, str] = {
    "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "DISABLE_TELEMETRY": "1",
    "DISABLE_AUTOUPDATER": "1",
    "DISABLE_ERROR_REPORTING": "1",
    "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
    "CLAUDE_CODE_DISABLE_FEATURE_FLAGS": "1",
    "CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS": "1",
}

#: Names the SDK itself manages; :func:`build_claude_worker_env` leaves them OUT of ``options.env``
#: (neither forwarded nor shadowed). The SDK sets ``CLAUDE_CODE_ENTRYPOINT=sdk-py`` before merging
#: ``options.env`` (an explicit ``''`` would override it); it requests the ``idle`` frames its query
#: loop waits for unless ``CLAUDE_CODE_SDK_READS_SESSION_STATE`` is already set (any value, even
#: ``''``, would stop it); and it injects a fresh W3C ``TRACEPARENT``/``TRACESTATE`` only for keys
#: absent from ``options.env``. All are non-secret.
_SDK_OWNED: frozenset[str] = frozenset(
    {"CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SDK_READS_SESSION_STATE", "TRACEPARENT", "TRACESTATE"}
)
_CONFIG_DIR_NAME = "CLAUDE_CONFIG_DIR"
# Windows: where the CLI finds Git Bash when git is not on PATH (portable / scoop installs).
# A path, not a secret; forwarded to the CLI worker only (the generic scrub shadows CLAUDE_*).
_GIT_BASH_PATH_NAME = "CLAUDE_CODE_GIT_BASH_PATH"

WorkerAuthMode = Literal["oauth_token", "login"]


def worker_auth_mode(source_env: Mapping[str, str] | None = None) -> WorkerAuthMode:
    """How the CLI worker authenticates under :func:`build_worker_env`'s credential policy.

    ``oauth_token``: a ``CLAUDE_CODE_OAUTH_TOKEN`` is forwarded.
    ``login``: no token; the CLI uses ``claude login`` credentials from its config dir.
    An ``ANTHROPIC_API_KEY`` never counts: it is always shadowed (subscription only).
    """
    src = os.environ if source_env is None else source_env
    if src.get(_OAUTH_TOKEN_NAME):
        return "oauth_token"
    return "login"


def resolve_worker_config_dir(source_env: Mapping[str, str] | None = None) -> Path:
    """The fixed scigent-owned ``CLAUDE_CONFIG_DIR`` used under token auth.

    ``SCIGENT_CLAUDE_CONFIG_DIR`` wins; otherwise ``<SCIGENT_HOME>/claude_config`` (``SCIGENT_HOME``
    defaults to ``~/.scigent_v2``, the same default as ``ScigentConfig.scigent_home``).
    """
    src = os.environ if source_env is None else source_env
    explicit = (src.get("SCIGENT_CLAUDE_CONFIG_DIR") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    home = (src.get("SCIGENT_HOME") or "").strip()
    return (Path(home).expanduser() if home else Path.home() / ".scigent_v2") / "claude_config"


def build_claude_worker_env(
    source_env: Mapping[str, str] | None = None,
    *,
    overrides: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The Claude Code CLI worker's ``options.env``: :func:`build_worker_env` + hermetic layer.

    Merge order (later wins): the generic allowlist scrub (which already shadows every inherited
    ``CLAUDE_*``/``CLAUDECODE``/``MCP_*`` var except the OAuth token), minus the SDK-owned names
    (:data:`_SDK_OWNED`), :data:`CLAUDE_WORKER_HERMETIC_ENV`, the ``CLAUDE_CONFIG_DIR`` policy, then
    ``overrides``.

    ``CLAUDE_CONFIG_DIR``: under ``oauth_token`` auth it is set to
    :func:`resolve_worker_config_dir` (isolates the worker from the user's personal CLI state and
    ``~/.claude.json`` lock contention). Under ``login`` auth it is left alone: an inherited value
    passes through untouched (the SDK merge keeps it) and an absent one keeps the CLI default,
    because that is where the login credentials live. Switching an existing install to the fixed
    dir strands its old session JSONLs, so each such session reseeds once (the kernel's
    resume-failure reseed path).
    """
    src = os.environ if source_env is None else source_env
    out = build_worker_env(src)
    login = worker_auth_mode(src) == "login"
    for name in list(out):
        upper = name.upper()
        if upper in _SDK_OWNED or (login and upper == _CONFIG_DIR_NAME):
            # Left to the SDK merge: SDK-owned names, and under login auth an inherited
            # CLAUDE_CONFIG_DIR (where the `claude login` credentials live).
            del out[name]
        elif upper == _GIT_BASH_PATH_NAME:
            out[name] = src[name]
    out.update(CLAUDE_WORKER_HERMETIC_ENV)
    if not login:
        out[_CONFIG_DIR_NAME] = str(resolve_worker_config_dir(src))
    if overrides:
        out.update(overrides)
    return out
