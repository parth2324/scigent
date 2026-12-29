"""The caller-authority fingerprint folded into the tool-result cache key (SOFT-2368).

**The defect this closes.** ``ProjectToolCache.key_for`` hashed ``[uid, pid, tool_name, params]`` and
nothing else. A cache HIT skips ``spec.func`` entirely — ``scigent/kernel/agent.py`` says so outright,
*"HIT: skip execution entirely (spec.func is NOT called)"* — so an authorization filter written inside a
tool's implementation was correct on every cold path and absent on every warm one. Any tool whose output
depends on the caller's role or persona therefore leaked across that boundary inside one ``(uid, pid)``
partition. The only defence was a per-tool ``volatile=True``: an **opt-out, defaulting to cacheable**, for
a security property. It produced three independent instances (SOFT-2286 ``load_skill``, SOFT-2360
``find_tools``, and a since-retired code-analysis tool found in that issue's own diff review) before this
module existed.

**The inversion.** :class:`ToolAuthority` is a required component of the key, so authority-divergent
callers mint distinct keys with no per-tool declaration. A tool author who does nothing gets isolation;
``volatile`` is demoted from a security mechanism to what it always should have been — a *correctness*
mechanism for results that must never be replayed at all (mutators, side effects, time-sensitive reads).

**Why a canonical serialization and never** ``hash()``. Cache rows outlive the process
(:meth:`ProjectToolCache.warm` rehydrates a partition from ``tool_result_cache`` on first touch), while
``str``/``frozenset`` hashing is ``PYTHONHASHSEED``-randomised. A ``hash()``-derived component would
silently re-partition the whole cache on every restart. Everything here routes through
:func:`~scigent.tool_cache._canonical.canonical_json`.

**Why the manifest projection is a DENYLIST.** An allowlist of scope-field names would swap one fail-open
default for another: add a scope field tomorrow, forget to list it, and two personas differing only on
that field mint the same key and serve each other's bodies. Here a field is authority-bearing *unless
explicitly excused*, so the failure mode of forgetting is an unnecessary cache miss, not a leak.

**Why persona id alone is insufficient.** Persona manifests load from ``bundled`` → ``users/<id>/agents``
→ ``projects/<id>/agents`` (last root wins by name), the latter two of which are inside the session write
sandbox. The registry loads once per process and cache rows outlive processes, so narrowing a persona's
``skill_scope`` on disk would otherwise keep serving pre-narrowing bodies under the unchanged id.

**Why** ``session_id`` **is deliberately absent.** Including it would destroy all cross-session dedup,
which is the cache's entire purpose. The exclusion is not justified by "the session-scoped tools are
already volatile" — that would be circular while the opt-out is being replaced. It is held honest by a
tripwire in ``tests/test_tool_cache_authority_tripwire.py`` asserting that every tool whose implementation
reaches a session read is uncacheable.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from scigent.tool_cache._canonical import canonical_json

if TYPE_CHECKING:  # pragma: no cover - typing only, and avoids importing the agents/profile layers here
    from scigent.agents.registry import AgentManifest
    from scigent.profile.role import AccessContext

# Bumping this invalidates every cached row by changing the key, without a hand-written purge migration.
# Bump it when the MEANING of an existing component changes — e.g. an edit to DEVELOPER_ONLY_TOOLS
# (``scigent/skills/exposure.py``), a change to effective-scope or retrieval semantics, or a change to the
# digest recipe below. Version 2 rotates stale pre-SOFT-2785 ``find_tools`` listings after those two
# semantics changed while the raw manifest projection could remain identical. Version 3 rotates
# pre-withdrawal discovery listings after ``tf_activity``, ``tf_enrichment``, and
# ``list_available_conditions`` left the live registry without changing the host manifest. Version 4
# retires pre-SOFT-3598 discovery rows that lack derived parameter-mode metadata. The salt
# lives INSIDE the hashed payload and never as a key prefix: ``_GUARD_SERVED_RE`` in
# ``scigent/tool_cache/expand.py`` matches hex only, so a ``v4:``-style prefix would silently break k6
# transcript compaction.
AUTHORITY_KEY_SCHEMA_VERSION: int = 4

# AgentManifest fields that CANNOT change what a tool returns. Everything else is authority-bearing by
# default (see the module docstring). Keep the reason for each in view when editing:
#   name/slash          - identity, already carried by ``persona_id``
#   description/tags/version/system_prompt_path/completion_rubric_path
#                       - prompt-and-display material; changes what the model is TOLD, never what a tool
#                         resolves or returns
#   discovery_status    - L10 presentation metadata; it reports capability state but grants no authority
#   skill_embed         - prompt eagerness only; load-time validation requires every embedded name to
#                         already be in skill_scope, so embedding cannot widen the persona's skill reach
#   reviewer_scope_evidence
#                       - documentary reviewer context; wording cannot change tool authority or results
#   display_description - display-only UI blurb (the web header info popover); never reaches a model
#                         surface, so wording cannot change tool authority or results
#   backend/model       - which LLM runs the turn, not which tools resolve
#   is_review_agent/review_completion/completion_review_rubric/review_gates/requires_clarify
#                       - turn-flow control
# ``return_contract`` is deliberately absent: it gates model-facing contract assembly, so changing
# it must rotate the authority digest.
# A field added to AgentManifest and left unclassified lands in the projection and fails CLOSED (an
# unnecessary miss). ``tests/test_tool_authority.py`` pins the split so that is a visible decision.
NON_AUTHORITY_MANIFEST_FIELDS: frozenset[str] = frozenset(
    {
        "name",
        "slash",
        "description",
        "discovery_status",
        "display_description",
        "skill_embed",
        "reviewer_scope_evidence",
        "version",
        "tags",
        "is_review_agent",
        "review_completion",
        "completion_review_rubric",
        "backend",
        "model",
        "system_prompt_path",
        "completion_rubric_path",
        "review_gates",
        "requires_clarify",
    }
)


def authority_manifest_fields() -> frozenset[str]:
    """The authority-bearing manifest fields: every declared field minus the excused ones."""
    from scigent.agents.registry import AgentManifest

    return frozenset(AgentManifest.model_fields) - NON_AUTHORITY_MANIFEST_FIELDS


@lru_cache(maxsize=8)
def _digest_policy(tools: frozenset[str], skills: frozenset[str], agents: frozenset[str]) -> str:
    return hashlib.sha256(canonical_json([sorted(tools), sorted(skills), sorted(agents)]).encode("utf-8")).hexdigest()[
        :16
    ]


def exposure_policy_digest() -> str:
    """Digest the live ``DEVELOPER_ONLY_*`` sets — the *content* of the role policy, not just the role.

    ``role`` in the key says *which side of the boundary the caller is on*; this says *where the boundary
    currently is*. They are separate facts: editing ``DEVELOPER_ONLY_TOOLS`` in
    :mod:`scigent.skills.exposure` changes what a ``user`` may see without changing any caller's role, so
    every row cached under the old policy becomes semantically stale while remaining key-identical.

    Folding this in makes that invalidation **mechanical**. The alternative — relying on whoever edits the
    frozensets to also remember to bump :data:`AUTHORITY_KEY_SCHEMA_VERSION` — is precisely the
    "a human must remember, for a security property" shape this whole issue exists to remove.

    The sets are module globals read at call time (so tests can monkeypatch them); the digest is
    :func:`~functools.lru_cache`-memoized on their values, so the steady state is one dict lookup per
    ``key_for`` rather than a rehash.
    """
    from scigent.skills.exposure import (
        DEVELOPER_ONLY_AGENTS,
        DEVELOPER_ONLY_SKILLS,
        DEVELOPER_ONLY_TOOLS,
    )

    return _digest_policy(DEVELOPER_ONLY_TOOLS, DEVELOPER_ONLY_SKILLS, DEVELOPER_ONLY_AGENTS)


def _normalize(value: Any) -> Any:
    """Normalize a projected manifest value so semantically-equal manifests digest equally.

    Scope fields are ``list[str]`` but ``apply_scope`` consumes them as ``set(scope)``
    (``scigent/agents/registry.py``), so element order carries no authorization meaning. Sorting here keeps a
    cosmetic YAML reorder from invalidating a persona's entire cache. Only all-string lists are sorted —
    a heterogeneous list is left alone rather than risking a ``TypeError`` on a future field.
    """
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return sorted(value)
    return value


def manifest_digest(manifest: AgentManifest | None) -> str | None:
    """Digest the authority-bearing projection of ``manifest``; ``None`` for a manifest-less session.

    Parameters
    ----------
    manifest : AgentManifest or None
        The active persona's manifest, or ``None`` for a session whose ``active_agent_id`` resolves to no
        registry entry.

    Returns
    -------
    str or None
        A hex sha256 over the canonicalized projection, or ``None`` when ``manifest`` is ``None``. A
        ``None`` digest does not collapse manifest-less sessions together: ``persona_id`` still separates
        them (see :meth:`ToolAuthority.build`).
    """
    if manifest is None:
        return None
    dumped = manifest.model_dump()
    projection = {
        field: _normalize(value) for field, value in dumped.items() if field not in NON_AUTHORITY_MANIFEST_FIELDS
    }
    return hashlib.sha256(canonical_json(projection).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ToolAuthority:
    """A caller's authorization identity, as far as it can affect a tool's OUTPUT.

    Frozen and hashable so it can be held as a value on an agent and used as an in-process dict key. Its
    *persisted* contribution is :meth:`canonical`, never ``hash()`` — see the module docstring.

    Attributes
    ----------
    role : str
        ``"user"`` — the only value the resolver can produce since SOFT-2372 step 2 closed the
        vocabulary. Resolved operator-side (``$SCIGENT_ROLE`` → ``~/.scigent_v2/role`` → default) and never
        caller-supplied.

        **Read the trust claim precisely.** This component was called trustworthy *because* the caller
        could not forge it. SOFT-2372 step 1 measured that premise false — a ``user`` session reached
        ``developer`` by four independent routes — and step 2 made it true again by removing the second
        role. So the property now holds **vacuously**: the axis is unforgeable because it has one
        value, not because the marker or env var is protected (neither is — SOFT-2440, SOFT-2173). The
        field is retained deliberately as the SOFT-1410 seam and still partitions the key, so the axis
        is ready if it returns — but re-opening it means re-establishing unforgeability from scratch,
        against a trusted authority. Prose correction tracked on SOFT-2368.
    entitlements : tuple[str, ...] or None
        Sorted for order-independence. ``None`` means "no scoping" and is deliberately distinct from an
        empty tuple ("scoped to nothing") — collapsing them would give an unscoped session and a
        fully-restricted one the same key. Inert today (SOFT-1410); carried now so entitlements need no
        second key migration.
    persona_id : str or None
        The session's ``active_agent_id``.
    manifest_digest : str or None
        :func:`manifest_digest` of the active persona's manifest.
    """

    role: str
    entitlements: tuple[str, ...] | None
    persona_id: str | None
    manifest_digest: str | None

    def token(self) -> str:
        """The persisted form: a canonical string, comparable across processes.

        Stored on ``tool_result_cache.authority`` at put and restored by ``warm``, so the dedup confirm can
        be UNCONDITIONAL — an entry that cannot prove which authority produced it is a miss. Without a
        persisted token the only evidence a warm row could offer was its truncated key, which is risk
        reduction rather than an invariant (an offline chosen-parameter search finds a collision at any
        fixed width).
        """
        return canonical_json(self.canonical())

    def canonical(self) -> list[Any]:
        """The JSON-able form folded into the cache key. Stable across processes and restarts."""
        return [
            self.role,
            list(self.entitlements) if self.entitlements is not None else None,
            self.persona_id,
            self.manifest_digest,
        ]

    @classmethod
    def build(
        cls,
        *,
        access: AccessContext,
        persona_id: str | None,
        manifest: AgentManifest | None,
    ) -> ToolAuthority:
        """Build the fingerprint from a session's already-resolved authority.

        Every argument is keyword-only and required: this is constructed from the values an agent fixed at
        construction, never re-resolved ambiently. Re-sampling ``resolve_role()`` per call would let
        ``$SCIGENT_ROLE`` or the marker file change the answer mid-session — the "fail-ambient, not
        fail-closed" shape SOFT-2360 rejected for ``_reachable_lookup``'s ``ctx``.
        """
        entitlements = getattr(access, "entitlements", None)
        return cls(
            role=str(getattr(access, "role", "user")),
            entitlements=tuple(sorted(entitlements)) if entitlements is not None else None,
            persona_id=persona_id,
            manifest_digest=manifest_digest(manifest),
        )
