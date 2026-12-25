"""Role resolution — the install capability boundary (d6.1).

A SCIGENT install runs as exactly one role: ``user``. It may author config-root extensions and run any
analysis; the gate denies writes outside the sandbox and denies ``DANGEROUS``/``HARDLINE`` shell
shapes.

Why there is only one role (SOFT-2372)
--------------------------------------
A second role, ``developer``, previously granted a repo-worktree write root, ``DEVELOPER_ONLY_*``
visibility, an architecture-transparency prompt note, and ``DANGEROUS`` shell shapes that
*escalated* (audited-allow) rather than hard-denying. It was removed because **it could not be
protected.**

The worker LLM runs as the **same OS user** as the operator, so no in-process file, path, or command
rule can distinguish "the operator chose ``developer``" from "the worker chose ``developer``" — the
distinguishing signal does not exist. Measured (SOFT-2372 step 1, 19 shapes executed in an isolated
``HOME``): a ``user``-role session reached ``developer`` by four independent routes — the supported
CLI writer (no path in the command), an env var on any descendant (no marker, no write at all), 17
raw marker-write shapes, and an in-process ``run_python`` write that traverses neither the write
policy nor the command policy. A simulated command-pattern fix closed 14 of 23 recorded cases and
missed the two cheapest routes.

A capability that cannot be granted cannot be self-granted, so the vocabulary — not the marker path
— is the boundary. Nothing legitimately needed dev mode when this landed, which is what made it
cheap.

**Re-opening is deliberate, not a revert.** When dev mode is wanted again it returns alongside a
trusted authority (real auth) or an OS boundary (SOFT-1327, separate uid or container) — the only
mechanisms that can actually tell operator from worker. Widening :data:`VALID_ROLES` alone
re-opens every route above, and will not type-check or run: the role parameters that used to thread
this axis through ``command_policy``, ``fs_policy`` and the gate were deleted, so a partial re-open
fails loudly rather than silently granting.

This module is the **single owner** of role resolution (spec §5); ``fs_policy``, ``command_policy``,
registry exposure, and the kernel import from here rather than re-reading the env/marker. Real auth
(GUI milestone) replaces the resolver body without changing its call sites.

Resolution precedence (first match wins):
1. ``$SCIGENT_ROLE`` (explicit per-process opt-in)
2. the ``~/.scigent_v2/role`` marker file (persistent install setting)
3. default ``user``

**Fail-safe to least privilege:** any unrecognized value — a typo, a stale ``developer`` marker, an
injected one — resolves to ``user`` with a warning naming the source. Elevation is never granted by
accident, and this is the path every removed route now lands on.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from scigent.config import ScigentConfig

log = logging.getLogger(__name__)

Role = Literal["user"]
#: The closed role vocabulary. Deliberately a one-tuple — see the module docstring. Widening it is
#: not sufficient to restore a second role (the downstream role parameters are gone) and is not
#: safe without a trusted authority.
VALID_ROLES: tuple[Role, ...] = ("user",)
DEFAULT_ROLE: Role = "user"


def _coerce(raw: str | None, *, source: str) -> Role | None:
    """Normalize a candidate role string; warn + drop unrecognized values.

    Normalization happens **before** the membership test, so ``"  DEVELOPER "`` and ``"developer\\n"``
    are rejected by the same path as the bare literal — a removed role cannot be smuggled back in by
    casing or whitespace.
    """
    if raw is None:
        return None
    value = raw.strip().lower()
    if not value:
        return None
    if value in VALID_ROLES:
        return value  # type: ignore[return-value]
    log.warning("ignoring unrecognized SCIGENT role %r from %s; defaulting to 'user'", raw, source)
    return None


def resolve_role_with_source(config: ScigentConfig | None = None) -> tuple[Role, str]:
    """Resolve the active role and report which source won: ``env`` | ``marker`` | ``default``.

    The single precedence implementation; :func:`resolve_role` delegates here. The ``source`` is for
    display only (``scigent role show`` / ``scigent doctor``) — never branch privilege on it.

    Note for test authors: ``source`` is nonetheless the only way to distinguish a *rejected* value
    from an *absent* one — a marker holding a removed role and no marker at all both resolve
    ``("user", "default")``. Assert ``source`` when the claim is about precedence or about the read
    path being live; assert the role alone when the claim is about refusal.
    """
    cfg = config or ScigentConfig.from_env()

    env_role = _coerce(os.environ.get(cfg.scigent_role_env), source="env")
    if env_role is not None:
        return env_role, "env"

    marker = cfg.role_marker_path
    try:
        if marker.exists():
            marker_role = _coerce(marker.read_text(encoding="utf-8"), source=str(marker))
            if marker_role is not None:
                return marker_role, "marker"
    except OSError as exc:  # unreadable marker must not crash the gate
        log.warning("could not read role marker %s: %s; defaulting to 'user'", marker, exc)

    return DEFAULT_ROLE, "default"


def resolve_role(config: ScigentConfig | None = None) -> Role:
    """Resolve the active role from env → marker → default (fail-safe to ``user``)."""
    return resolve_role_with_source(config)[0]


def write_role_marker(config: ScigentConfig, role: str) -> Path:
    """Persist the install-role marker (mode 0600); returns the marker path.

    Backs ``scigent role set <role>``. Validates membership in :data:`VALID_ROLES` and raises
    :class:`ValueError` on anything else — nothing is written on rejection, so a typo cannot leave a
    half-written marker, and an already-valid marker is left byte-identical.

    **The marker carries no authority.** It was previously documented as "a local capability flag,
    not an auth boundary (single-tenant install): whoever can write ``~/.scigent_v2/role`` IS the
    install owner." That sentence was load-bearing and **false**: SOFT-2372 measured the worker's
    ``Bash`` tool writing this file by 17 shapes, plus ``run_python`` writing it in-process, so the
    worker qualified as "the install owner" under it. The marker is still worker-writable — closing
    that is SOFT-2440 (config root) and SOFT-2173 (in-process) — which is exactly why the boundary
    now lives in the **vocabulary** instead. Writing ``developer`` here is inert: it names no role,
    so :func:`_coerce` discards it and the resolver reports ``user``.
    """
    if role not in VALID_ROLES:
        raise ValueError(f"invalid role {role!r}; must be one of {VALID_ROLES}")
    marker = config.role_marker_path
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(f"{role}\n", encoding="utf-8")
    marker.chmod(0o600)
    return marker


@dataclass(frozen=True, slots=True)
class AccessContext:
    """The resolved access scope for a session.

    Today this is just the install's :data:`Role` in a typed envelope, but it is the forward-compat
    seam the tiered-access epic (SOFT-1410) plugs into: ``entitlements`` will become a per-user
    need-to-know boundary once GUI auth lands. ``entitlements is None`` means "no scoping" — see
    everything the role allows; a set would restrict disclosure to named entitlements. d6 ships only
    the role axis, so ``entitlements`` stays ``None``.

    Baked in now (rather than passing a bare ``role`` string) because every exposure surface takes
    ``ctx: AccessContext`` — adding the third access axis later changes only this class and the
    resolver, never the call sites.

    :meth:`__post_init__` makes this the **enforced** door onto the role axis: a caller cannot
    assemble a context for a role the resolver is unable to produce.
    """

    role: Role
    entitlements: frozenset[str] | None = None

    def __post_init__(self) -> None:
        """Refuse any role outside :data:`VALID_ROLES`.

        The standing rule is that a policy ceiling resolves from a trusted authority — a caller may
        request *less* authority, never more. ``resolve_access_context`` is the only production
        construction and cannot trip this, so the guard exists for every *other* caller: a test, a
        future seam, or a deserializer that would otherwise mint an authority the resolver refuses.

        Validates against the whole vocabulary rather than blocklisting the removed role, so
        ``root``, ``""`` and ``None`` are refused too — those were silently accepted before.
        """
        if self.role not in VALID_ROLES:
            raise ValueError(f"invalid role {self.role!r}; must be one of {VALID_ROLES}")


def resolve_access_context(config: ScigentConfig | None = None) -> AccessContext:
    """Resolve the session's :class:`AccessContext`.

    Wraps :func:`resolve_role` so the role axis stays single-owner; ``entitlements`` is reserved for
    SOFT-1410 and left ``None`` (≡ "all") today.
    """
    return AccessContext(role=resolve_role(config))
