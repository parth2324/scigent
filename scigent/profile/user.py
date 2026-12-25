"""LocalProfile — the caller's (user, project) partition carrier.

Named for the single-user MVP it was written for, where one process meant one user, one project,
and therefore one profile: :func:`get_profile`'s module singleton WAS the caller. The gateway broke
that premise without retiring it — it hosts many sessions per process and constructs every agent
with an explicit profile, so the singleton in a server belongs to nobody and stays at its
``local``/``default`` defaults forever. Anything reading it for a partition therefore read the WRONG
partition (SOFT-2993 follow-up): the ``memory`` tool wrote every fact into project 1 regardless of
the session's project, and campaigns were stamped the same way.

So the singleton is now a process BOOTSTRAP DEFAULT, not an authority. The authority is the session:
``sessions`` row → ``agent.profile`` → :func:`set_active_profile` (bound per tool dispatch) →
:func:`get_profile`. The first arrow is ``ScigentGateway._make_agent`` sourcing a rehydrated session's
partition from the row (SOFT-2993) — without it this seam would faithfully publish a profile that a
cold rehydrate had already reset to ``default``, which is why the two land together. In the CLI
nothing binds and the singleton still answers, which is correct there — one process, one user.
"""

from __future__ import annotations

import getpass
import threading
from contextvars import ContextVar

from pydantic import BaseModel, Field


class LocalProfile(BaseModel):
    user_id: str = "local"
    project_id: str = "default"
    # Integer FK IDs resolved from users/projects tables at KernelAgent init time.
    # Default to 1 (the seeded 'local'/'default' rows) so pre-init reads are safe.
    user_id_int: int = 1
    project_id_int: int = 1
    username: str = Field(default_factory=getpass.getuser)
    agent_stack: list[str] = Field(default_factory=lambda: ["scigent_host"])

    @property
    def active_agent(self) -> str:
        return self.agent_stack[-1]

    def push_agent(self, agent_id: str) -> None:
        if len(self.agent_stack) >= 4:
            raise RuntimeError("Agent stack max depth (4) exceeded.")
        self.agent_stack.append(agent_id)

    def pop_agent(self) -> str:
        if len(self.agent_stack) <= 1:
            raise RuntimeError("Cannot pop the base agent (scigent_host).")
        return self.agent_stack.pop()


_PROFILE: LocalProfile | None = None
_LOCK = threading.RLock()

#: The profile of the session whose tool dispatch is executing on this thread, or ``None`` outside
#: one. A ContextVar rather than a global precisely because a gateway process runs many sessions.
#: What keeps it correct under ``_dispatch_tools_concurrent`` is NOT thread identity — pool threads
#: are reused, so a per-thread binding would leak from one session's tool call into the next call
#: that landed on that thread. It is that each tool future is submitted through
#: ``contextvars.copy_context().run``, so the publish lands in a single-use ``Context`` that dies
#: with the call (see ``set_active_profile``).
_ACTIVE_PROFILE: ContextVar[LocalProfile | None] = ContextVar("scigent_active_profile", default=None)


def set_active_profile(profile: LocalProfile | None) -> None:
    """Publish *profile* as the caller for the tool dispatch running in this Context.

    No reset token, and it does not need one: every tool call in a batch is submitted as
    ``ex.submit(contextvars.copy_context().run, ...)`` (``_dispatch_tools_concurrent``), so this
    ``set`` lands in a single-use ``Context`` copy that is discarded when the call returns. Verified,
    not assumed — a probe through the real dispatch path shows the host thread still reading the
    process default afterwards. (A DIRECT ``_invoke_tool`` call on the host thread, which only tests
    make, does leave the binding set on that thread; harmless, since the next dispatch re-publishes.)

    One consequence worth knowing: work a tool hands to a bare ``threading.Thread`` does NOT inherit
    the binding (a new thread starts from an empty Context), so it falls back to the process default.
    Anything partition-scoped in a tool must read the profile on the dispatch thread and pass it down.
    """
    _ACTIVE_PROFILE.set(profile)


def process_profile() -> LocalProfile:
    """The process-wide default profile, ignoring any ambient binding.

    Exists so ``ScigentAgent(profile=None)``'s fallback can keep meaning "the process default" rather
    than silently ADOPTING the dispatching session's own profile object — the constructor mutates
    what it adopts (``user_id_int``/``project_id_int`` are resolved in place), so aliasing a live
    session's carrier would let one agent re-own another mid-turn. That is the same hazard
    ``scigent.delegation.spawn._child_profile`` documents when it insists on a FRESH ``LocalProfile``
    for every child rather than the parent's object.
    """
    global _PROFILE
    with _LOCK:
        if _PROFILE is None:
            _PROFILE = LocalProfile()
        return _PROFILE


def get_profile() -> LocalProfile:
    """The caller's profile: the active session's when one is bound, else the process default.

    Prefer the ambient binding — in a gateway process the singleton is nobody's profile (see the
    module docstring). The fallback is what keeps the CLI, where no binding exists and the agent
    adopts and resolves the singleton in place, working unchanged.
    """
    active = _ACTIVE_PROFILE.get()
    if active is not None:
        return active
    return process_profile()
