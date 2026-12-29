"""Which tool calls are kernel MECHANISM rather than a step the agent took — shared by every platform.

This lived in the (now removed) web platform's ``activity.py`` when its Agents panel was the only surface that
had not caught up. It is not a UI fact: the delegation layer (``scigent.delegation.child_sessions``)
and the session host's activity index (``scigent.session_host.activity``) both apply it, and neither
may import a UI package to reach the predicate. So the rule sits here, a dependency-free leaf both
can take.

It stays sourced off :data:`~scigent.agents.capability_policy.EXEMPT_TOOL_NAMES` and
:data:`~scigent.agents.capability_policy.HOST_ONLY_TOOL_NAMES` rather than second literals.
"""

from __future__ import annotations

from scigent.agents.capability_policy import EXEMPT_TOOL_NAMES, HOST_ONLY_TOOL_NAMES


def is_internal_mechanism_tool(tool_name: str | None) -> bool:
    """True when a tool call is kernel or host plumbing (exempt or host-only) and is never shown to the user."""
    return tool_name in EXEMPT_TOOL_NAMES or tool_name in HOST_ONLY_TOOL_NAMES
