"""Shared policy-decision result for the containment gate (d1 shared contract).

``Decision`` is the single canonical result type returned by every gate policy —
``fs_policy.WritePolicy.check_write``, ``command_policy.evaluate_bash``, and the
``resource_governor`` checks. It is deliberately tiny and frozen so it is cheap to
construct in the hot ``can_use_tool`` path and safe to cache.

Per the shared-contracts ruling (spec §5), this module is the **single home** of
``Decision`` — d6/d7/d2 import it here rather than redefining it.

Semantics
---------
- ``allow=True``  → permit the action (``ALLOW`` is the shared singleton).
- ``allow=False`` → deny (a write outside the sandbox, a ``DANGEROUS`` or ``HARDLINE``
  shell command, a resource-cap breach). There is no third state.

A third state existed until SOFT-2372 step 2: ``allow=False`` + ``escalate=True`` meant
"blocked *but* eligible for an escalation/audit path", produced only for a ``developer``-role
``DANGEROUS`` command and mapped by the gate to an audited **allow**. Both ends were removed
together with the ``developer`` role. Worth recording *why*, because the flag read as harmless:
the gate's consumer was generic over **every** Layer-0 producer, not just the command policy, so
any decision that ever carried ``escalate=True`` — including one from the write path — became an
allow without review. A two-state ``Decision`` cannot express that shape at all.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Decision:
    """The result of a containment policy check.

    Parameters
    ----------
    allow:
        Whether the action is permitted.
    reason:
        Human-readable rationale (empty when allowed). Surfaced to the worker on
        deny and written to the tool audit.
    """

    allow: bool
    reason: str


#: Shared singleton for the common "permit" outcome — avoids reallocating the
#: most frequent Decision on every gated call.
ALLOW = Decision(allow=True, reason="")


def deny(reason: str) -> Decision:
    """Build a deny.

    There is no ``escalate()`` counterpart. ``Decision`` carried an ``escalate`` flag and this module
    an ``escalate()`` factory until SOFT-2372 step 2: the only producer was ``command_policy``'s
    developer branch, and the only consumer mapped it to an audited **allow** in the gate. That
    consumer was generic over every Layer-0 producer — including the write path — so it was a latent
    fail-open reachable by anything that ever returned an escalating decision. Both halves were
    removed together; a human-in-the-loop approval channel re-adds them deliberately, with an
    approval step rather than an auto-allow.
    """
    return Decision(allow=False, reason=reason)
