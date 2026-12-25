"""Skills Registry — SKILL.md procedures.

MVP: index-only. Bodies load on demand. Plan 03 Tasks 3.1-3.6 add full
invocation + curator + verification.
"""

from scigent.skills.index import SkillsIndex, get_skills_index
from scigent.skills.scope import SkillScope, UnscopedPolicy

__all__ = ["SkillScope", "SkillsIndex", "UnscopedPolicy", "get_skills_index"]
