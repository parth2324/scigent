"""Session-level primitives that sit above ``scigent.state`` (plan §3.0).

``scigent.sessions.fork`` is the one fork primitive: an offline fork of a Claude Code transcript,
the stub-entry writer that gives a forked transcript a *representation* of complex state instead
of a copy of it, the per-mode complex-state policy, and the scigent-side ``sessions`` row fork.

Kept import-light on purpose: importing the package does not import the SDK or the state DB.
"""

from __future__ import annotations

__all__ = ["fork"]
