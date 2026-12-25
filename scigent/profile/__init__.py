"""Profile State — user identity, active agent stack, preferences.

MVP: single-user (`local`), single-project (`default`), trivial active-agent
stack with `scigent_host` at the base. Plan 01 Tasks 1.6-1.7 replace this with
auth, JWT, project memberships, role-based permissions.
"""

from scigent.profile.user import LocalProfile, get_profile, process_profile, set_active_profile

__all__ = ["LocalProfile", "get_profile", "process_profile", "set_active_profile"]
