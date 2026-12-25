"""Canonical host-session authority predicate, and the root-persona set.

:data:`ROOT_PERSONAS` / :func:`is_root_persona` answer "may this persona own a root session" (the
host and the code-dev persona). :func:`is_host_session` stays the narrower host-only rule below.

This module is the only authorized spelling of the combined identity/delegation rule for host-only
context and tools. Three choices are deliberate:

* ``getattr(context, "active_agent_id", None)`` makes missing authoritative identity fail closed.
* ``getattr(context, "spawn_kind", "delegate")`` makes an *absent attribute* fail closed toward
  denial. It does not apply to an explicit ``None``: the MCP seam sets ``spawn_kind=None``, where
  the default never fires, and a depth-zero ``scigent_host`` with no delegation edge is correctly the
  host case.
* identity is checked before the deferred :mod:`scigent.delegation.spawn` import, preserving both
  non-host fail-fast ordering and the kernel/delegation import boundary.

Legacy bound contexts missing ``spawn_kind`` now receive a structured ``host_only`` refusal instead
of leaking ``AttributeError``. That is an intentional fail-closed improvement, not compatibility
with an alternate host-session spelling.
"""

from __future__ import annotations

from typing import Final, Protocol

HOST_AGENT_ID: Final = "scigent_host"

#: The persona that runs code-development root sessions (buffered edits, active directory).
CODE_DEV_AGENT_ID: Final = "code_dev"

#: Personas a user may start a ROOT session as. Pinned equal to the set of bundled manifests that
#: declare ``root_selectable: true`` (``tests/agents/test_code_dev_persona.py``), so a new root persona
#: needs both a manifest flag and an entry here. Use :func:`is_root_persona` instead of comparing a
#: persona against ``"scigent_host"``: that literal misclassifies a code-dev root as a child.
ROOT_PERSONAS: Final[frozenset[str]] = frozenset({HOST_AGENT_ID, CODE_DEV_AGENT_ID})


def is_root_persona(persona: str | None) -> bool:
    """Whether ``persona`` may own a root (non-delegated) session. ``None`` means the host default."""
    return (persona or HOST_AGENT_ID) in ROOT_PERSONAS


class HostSessionContext(Protocol):
    active_agent_id: str
    spawn_kind: str | None


def is_host_session(context: HostSessionContext | None) -> bool:
    if context is None:
        return False
    active_agent_id = getattr(context, "active_agent_id", None)
    if active_agent_id != HOST_AGENT_ID:
        return False
    spawn_kind = getattr(context, "spawn_kind", "delegate")
    from scigent.delegation.spawn import _current_depth

    return not (_current_depth() > 0 or spawn_kind == "delegate")
