"""The skill AUTHORIZATION boundary — one chokepoint, two stages (SOFT-2286).

Tools have had a hard authorization boundary for a while (``tool_reachable``, enforced at
resolution). Skills had **none**: the analogous field ``skill_scope`` was applied at
exactly ONE site — the L6 system-prompt render (``scigent/kernel/agent.py``) — and even there
only when a manifest happened to be present. Everything else that resolved a skill (the
``load_skill`` tool, the classifier's slash/label load, the gateway's ``known_skills``
set, the provenance consult hint, a delegated child's prompt) applied no persona filter,
so ``skill_scope`` was a *disclosure* filter that any caller could step around by naming a
skill directly.

:class:`SkillScope` is the single place those two filters compose, so a seventh call site
cannot drift from the other six:

1. **role** — :func:`scigent.skills.exposure.visible_skills`. A ``user`` never sees a
   ``DEVELOPER_ONLY`` skill; matching is by ``.name`` *and* ``.slash``.
2. **persona** — :func:`scigent.agents.registry.apply_skill_scope` (``skill_scope``).

Every public method here is defined in terms of :meth:`SkillScope.visible`, so there is
exactly one filter implementation to audit.

Why the unscoped policy is an explicit parameter
------------------------------------------------
``ScigentAgent`` resolves ``agent_manifest or get_agents_registry().get(active_agent_id)``,
and an unregistered id yields ``None``. Two shipped construction sites reach that state and
they want **opposite** answers:

* the legacy ad-hoc delegated worker (``scigent/delegation/spawn.py``, ``delegate_worker``) is
  a privilege-escalation vector — its tools are inherited from its parent, so a
  manifest-less child must **DENY**;
* the ``bg_review`` skill-curator fork (``skill_curator``, unregistered) exists **to read
  skill bodies**, runs read-only under ``_turn_dry_run``, and swallows failures into
  ``{"error": ...}`` on a post-turn background ticker — so denying it would break it
  *silently*. It must **ALLOW**.

Because no single default is correct, the decision travels as
:class:`UnscopedPolicy` and each manifest-less construction site states its intent.
``DENY`` is the default so a *future* manifest-less site is safe by omission.

**The policy must not be inferred from a ``None`` manifest.** ``skill_scope`` defaults to
``["*"]`` and the agents registry scans the user and project roots, overwriting by name —
so an authored ``delegate_worker.yaml`` would otherwise turn a DENY into full access.
Authority travels on this object, never on the absence of a manifest.

Asymmetry with tools, deliberately
----------------------------------
Tool scoping *passes through* on a ``None`` manifest and that is defensible: a delegated
child's tool surface is already bounded upstream by its parent's allowlist. Nothing bounds
its **skill** surface, which is why skills deny where tools pass through. Do not "fix" the
inconsistency by relaxing this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Protocol

from scigent.agents.registry import apply_skill_scope
from scigent.skills.exposure import visible_skills
from scigent.skills.index import _PRECEDENCE, normalize_tool_name

if TYPE_CHECKING:
    from scigent.agents.registry import AgentManifest
    from scigent.profile.role import AccessContext
    from scigent.skills.index import SkillEntry


class SkillIndexLike(Protocol):
    """The only thing :class:`SkillScope` needs from a skills index.

    Declared structurally so the scope object stays testable without constructing a real
    filesystem-backed :class:`~scigent.skills.index.SkillsIndex`, and so a caller may pass a
    partition-scoped index without this module knowing about partitions.
    """

    def list_all(self) -> list[SkillEntry]:  # pragma: no cover - protocol
        ...


class UnscopedPolicy(str, Enum):
    """What a session with **no** persona manifest may see.

    ``str``-valued so it survives a config/JSON round-trip and reads legibly in a log line.
    """

    DENY = "deny"
    """No skills at all. The default — a new manifest-less call site is safe by omission."""

    ALLOW = "allow"
    """Role filter only. A deliberate, per-site opt-in; see the module docstring."""


@dataclass(frozen=True, slots=True)
class SkillScope:
    """One session's resolved skill authority.

    Frozen because it is published on a ``ContextVar`` and read from other threads (the
    in-process MCP server's ``asyncio.to_thread`` hop, delegated children's copied
    contexts). An immutable value cannot be mutated out from under a concurrent reader.

    Parameters
    ----------
    access
        The session's role envelope. Applied first, and never relaxed by ``unscoped``.
    manifest
        The active persona's manifest, or ``None`` for a manifest-less session. When
        ``None``, ``unscoped`` decides — the absence of a manifest is *not* itself a
        grant.
    unscoped
        What a ``None`` manifest means. See :class:`UnscopedPolicy`.
    """

    access: AccessContext
    manifest: AgentManifest | None = None
    unscoped: UnscopedPolicy = UnscopedPolicy.DENY

    def visible(self, entries: list[SkillEntry]) -> list[SkillEntry]:
        """Filter *entries* to what this session may see: role, then persona.

        The single filter implementation in this module. Order is deliberate — the role
        stage runs first and unconditionally, so ``UnscopedPolicy.ALLOW`` relaxes only the
        persona stage and can never widen past the role boundary.

        A ``["*"]`` persona scope returns the *same* entry objects in their input order
        (``apply_scope`` copies the list, not the members), which the L6 render's
        byte-stability invariant depends on.
        """
        allowed = visible_skills(entries, ctx=self.access)
        if self.manifest is not None:
            return apply_skill_scope(self.manifest, allowed)
        return allowed if self.unscoped is UnscopedPolicy.ALLOW else []

    def names(self, *, index: SkillIndexLike) -> list[str]:
        """In-scope skill names — what a denial message may enumerate.

        Never the global roster: this is the list a denied caller is allowed to learn
        about, so for an empty-scope persona it is exactly empty.
        """
        return [e.name for e in self.model_loadable(index.list_all())]

    def model_loadable(self, entries: list[SkillEntry]) -> list[SkillEntry]:
        """Visible entries a model may discover or load without direct user invocation."""
        return [entry for entry in self.visible(entries) if not entry.user_only]

    def slash_tokens(self, *, index: SkillIndexLike) -> set[str]:
        """In-scope slash tokens, keyed ``slash or name`` — the spelling dispatch matches.

        Mirrors how the gateway builds ``known_skills`` (``SkillEntry.slash`` falling back to
        ``.name``), so a caller can intersect the two without re-deriving the key. Returns a
        fresh set each call: the gateway hands one ``known_skills`` object to every session, so
        an in-place filter would corrupt other personas.
        """
        return {(e.slash or e.name) for e in self.visible(index.list_all())}

    def resolve(self, name: str, *, index: SkillIndexLike) -> SkillEntry | None:
        """Resolve *name* to an entry this session may read, else ``None``.

        Returns ``None`` for an out-of-scope name that *exists* and for one that does not,
        so the caller cannot distinguish them — the denial path must not double as a roster
        oracle. Callers therefore render one identical structured error for both cases.
        """
        for entry in self.model_loadable(index.list_all()):
            if entry.name == name:
                return entry
        return None

    def owners_for_tool(self, tool_name: object, *, index: SkillIndexLike) -> list[SkillEntry]:
        """Visible, precedence-resolved skills claiming *tool_name* as a primary procedure.

        Filtering precedes matching, exactly like :meth:`resolve_slash`, so an out-of-scope
        claimant is neither selectable nor disclosed. ``SkillsIndex.list_all`` has already
        applied root precedence, so a custom shadow and its bundled predecessor cannot both own.
        """
        normalized = normalize_tool_name(tool_name)
        if normalized is None:
            return []
        return [entry for entry in self.visible(index.list_all()) if normalized in entry.governs_tools]

    def resolve_slash(self, token: str, *, index: SkillIndexLike) -> SkillEntry | None:
        """Resolve a user-typed slash *token* within the in-scope set, else ``None``.

        Filters **before** matching, deliberately. Matching first would let a
        higher-precedence out-of-scope entry win the token and then resolve to ``None``,
        silently suppressing an in-scope lower-precedence claimant — the same bug already
        fixed for :meth:`~scigent.skills.index.SkillsIndex.skill_for_data_class`.

        Mirrors ``SkillsIndex.slash_to_skill``'s ordering otherwise: an exact ``.slash``
        match beats a ``.name`` match, and within each pass the higher-precedence root
        wins.
        """
        ordered = sorted(self.visible(index.list_all()), key=lambda e: _PRECEDENCE.index(e.root))
        for entry in ordered:
            if entry.slash == token:
                return entry
        for entry in ordered:
            if entry.name == token:
                return entry
        return None

    def allows(self, name_or_slash: str, *, index: SkillIndexLike) -> bool:
        """Is *name_or_slash* reachable by this session **as a slash token**?

        Slash-keyed by construction — it delegates to :meth:`resolve_slash`, which matches
        ``.slash`` before ``.name``.

        **Not the predicate for a name.** The provenance consult hint (SOFT-2286 B5) resolves
        a NAME from a skill's ``covers:`` reverse map, and ``load_skill`` resolves that name
        with :meth:`resolve` — an exact ``.name`` match. Asking this method instead would
        answer a different question: given a visible skill whose ``.slash`` equals a hidden
        skill's ``.name``, it returns ``True`` for a name ``load_skill`` will refuse, which
        is precisely the dead-end advisory B5 removes. Callers holding a name must use
        :meth:`resolve`; this stays for slash-token callers (the gateway's spelling).
        """
        return self.resolve_slash(name_or_slash, index=index) is not None
