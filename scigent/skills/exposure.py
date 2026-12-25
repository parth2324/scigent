"""Registry exposure — the single chokepoint that decides which skills, tools, and agents a session
may even SEE.

This is a *disclosure* boundary, distinct from the *enforcement* boundary in the gate (``fs_policy``
/ ``command_policy`` at ``build_can_use_tool`` Layer 0). A gated extension is filtered here so it
never enters a session's slash-name set or tool specs in the first place — invisible, not merely
non-invokable.

**The sets below are now a permanent denylist (SOFT-2372 step 2).** They were a *developer-only*
surface: a ``user`` never saw them, a ``developer`` saw everything. The ``developer`` role was
removed because it could not be protected — a worker LLM runs as the same OS user as the operator
and reached it by four independent routes (see :mod:`scigent.profile.role`). With one role in the
vocabulary these names are hidden from **every** agent session, and there is no bypass to grant.

The sets are currently EMPTY. Their first inhabitants (SOFT-2106: a general-purpose Python
code-analysis tool and its skill) were retired outright once the code-dev persona's ``code_open``
tool covered file outlines (owner decision Q16, 2026-12-24), so there is nothing left to hide. The
mechanism stays: it is the one disclosure chokepoint, and the tool-result cache digests these sets
(:func:`scigent.tool_cache.authority.exposure_policy_digest`), so adding a name later is mechanical.

Matching is by the item's ``.name`` (and, for skills/agents, the ``.slash`` token too, since that is
what the gateway keys ``known_skills`` / ``known_agents`` on). The sets are read at call time (module
globals), so tests can monkeypatch them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from scigent.profile.role import AccessContext

if TYPE_CHECKING:
    from scigent.agents.registry import AgentManifest
    from scigent.kernel.agent import ToolSpec
    from scigent.skills.index import SkillEntry

# Gated names — hidden from every session. Matched against the item's ``.name`` (and ``.slash`` for
# skills/agents; the gateway keys ``known_skills`` on the slash token). All empty today (module
# docstring); the mechanism is covered by monkeypatched non-empty sets in the exposure tests.
DEVELOPER_ONLY_SKILLS: frozenset[str] = frozenset()
DEVELOPER_ONLY_AGENTS: frozenset[str] = frozenset()
DEVELOPER_ONLY_TOOLS: frozenset[str] = frozenset()


def visible_skills(entries: list[SkillEntry], *, ctx: AccessContext) -> list[SkillEntry]:
    """Skills ``ctx`` may see — gated names are dropped, unconditionally.

    ``ctx`` is retained and still required even though no branch reads it. It is the SOFT-1410
    entitlements seam every exposure surface takes, and keeping it means re-introducing a
    disclosure axis changes this function's body rather than every call site. Deliberately NOT
    removed as a dead parameter: unlike the role arguments deleted from ``evaluate_bash`` /
    ``WritePolicy``, this one has a scheduled consumer.
    """
    return [e for e in entries if e.name not in DEVELOPER_ONLY_SKILLS and e.slash not in DEVELOPER_ONLY_SKILLS]


def visible_agents(manifests: list[AgentManifest], *, ctx: AccessContext) -> list[AgentManifest]:
    """Agents ``ctx`` may see — symmetric to :func:`visible_skills`."""
    return [m for m in manifests if m.name not in DEVELOPER_ONLY_AGENTS and m.slash not in DEVELOPER_ONLY_AGENTS]


def visible_tool_specs(specs: list[ToolSpec], *, ctx: AccessContext) -> list[ToolSpec]:
    """Tool specs ``ctx`` may see — gated tool names dropped (tools have no slash)."""
    return [s for s in specs if s.name not in DEVELOPER_ONLY_TOOLS]
