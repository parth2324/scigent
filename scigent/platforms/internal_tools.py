"""Which tool calls are kernel MECHANISM rather than a step the agent took — shared by every platform.

This lived in the (now removed) web platform's ``activity.py`` when its Agents panel was the only surface that
had not caught up. It is not a UI fact: the delegation layer (``scigent.delegation.child_sessions``)
and the session host's activity index (``scigent.session_host.activity``) both apply it, and neither
may import a UI package to reach the predicate. So the rule sits here, a dependency-free leaf both
can take.

It stays sourced off :data:`~scigent.agents.capability_policy.EXEMPT_TOOL_NAMES` rather than a second
``"expand_tool_result"`` literal — see :func:`is_internal_mechanism_tool`.
"""

from __future__ import annotations

from scigent.agents.capability_policy import EXEMPT_TOOL_NAMES


def is_internal_mechanism_tool(tool_name: str | None) -> bool:
    """True when this tool call is kernel MECHANISM rather than a step the agent took.

    The one member today is ``expand_tool_result``, the k8/SOFT-1725 cache-drill wire: the model is
    handed a stubbed tool result and calls this to re-reveal one more level of a result the kernel
    ALREADY HAS. Every other surface already treats it as internal — it is exempt from capability
    gating (:data:`~scigent.agents.capability_policy.EXEMPT_TOOL_NAMES`), rides the provider tool spec with
    ``internal: True``, and is never itself cached or stubbed — and the web transcript renderer hides
    its card (``renderItems.ts`` ``INTERNAL_TOOL_NAMES``). The user-visible "what it is doing" surfaces
    (the web Agents-panel main row, the CLI thinking box) are the ones that had not caught up.

    Sourced off ``EXEMPT_TOOL_NAMES`` rather than a second literal on purpose. The two rules are not
    the same rule — one is "always allowed", this one is "never rendered" — but they are answered by
    the same fact ("kernel-authored plumbing, not the persona's own work"), and a duplicated
    ``"expand_tool_result"`` string in a render layer is a drift hazard the moment a second wire is
    added: the name would have to be remembered in a module nobody touches when adding it.

    Distinct from ``session_host.activity.REVIEW_TOOL_NAME``, which is dropped WHOLESALE (no card, no
    panel row) because a review is a governance step with no tool behind it at all. A drill is a real
    call with a real ``tool_audit`` row; only its user-visible representation as "a step the agent
    took" goes away. The OPERATOR surfaces keep the truth: the gateway still reports the live
    ``current_span``, so ``scigent sessions`` still shows a running drill.

    Parameters
    ----------
    tool_name:
        The beat's ``tool_name`` / the live span index's ``current`` value. ``None`` (no tool running)
        is not internal — it is nothing, and the callers already render it as "no live span".

    Returns
    -------
    bool
        ``True`` when the name must not reach a user-visible "what it is doing" surface.
    """
    return tool_name in EXEMPT_TOOL_NAMES
