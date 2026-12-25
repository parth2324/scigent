"""Agents Registry — AGENT.yaml personas.

MVP: registry-only. Backend dispatch (claude_code, codex, etc.) lands with
Plan 03 Tasks 3.13-3.16.
"""

from scigent.agents.registry import (
    AgentManifest,
    AgentsRegistry,
    apply_scope,
    apply_skill_scope,
    apply_tool_reachable,
    apply_tool_scope,
    effective_tool_scope,
    get_agents_registry,
)

__all__ = [
    "AgentManifest",
    "AgentsRegistry",
    "apply_scope",
    "apply_skill_scope",
    "apply_tool_reachable",
    "apply_tool_scope",
    "effective_tool_scope",
    "get_agents_registry",
]
