"""Registry exposure — the single chokepoint that decides which tools and agents a session may even
SEE.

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

Matching is by the item's ``.name``. The sets are read at call time (module globals), so tests can
monkeypatch them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from scigent.profile.role import AccessContext

if TYPE_CHECKING:
    from scigent.agents.registry import AgentManifest
    from scigent.kernel.agent import ToolSpec

# Gated names — hidden from every session, matched against the item's ``.name``. All empty today
# (module docstring); the mechanism is covered by monkeypatched non-empty sets in the exposure tests.
DEVELOPER_ONLY_AGENTS: frozenset[str] = frozenset()
DEVELOPER_ONLY_TOOLS: frozenset[str] = frozenset()


def visible_agents(manifests: list[AgentManifest], *, ctx: AccessContext) -> list[AgentManifest]:
    """Agents ``ctx`` may see — gated names are dropped, unconditionally."""
    return [m for m in manifests if m.name not in DEVELOPER_ONLY_AGENTS]


def visible_tool_specs(specs: list[ToolSpec], *, ctx: AccessContext) -> list[ToolSpec]:
    """Tool specs ``ctx`` may see — gated tool names dropped (tools have no slash)."""
    return [s for s in specs if s.name not in DEVELOPER_ONLY_TOOLS]
