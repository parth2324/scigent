"""Permission UI (throttling plan §D; owner decisions X3/X4/Q1/Q2, 2026-12-24).

* :mod:`~.store` - :class:`PermissionTracker`: the open requests the window knows about, fed by
  ``hub.permissionRequested`` / ``permissionResolved`` and ``core.pending_permissions`` (reload / switch).
* :mod:`~.cards` - :class:`PermissionCardStack`: approve / deny / always cards above the composer, with
  the 60-minute countdown and which agent (and which ancestor) is asking.
* :mod:`~.badges` - the Subagents tree badges (``ChildTreeModel.set_permission_badges``).
* :mod:`~.contracts_section` - the "Access contracts" section (user-only grants, per session or per project).
* :mod:`~.install` - :func:`install_permission_ui`, the one call the main window makes.

UI text here is for the user only: nothing in this package is model-facing.
"""

from __future__ import annotations

from scigent.platforms.qt.permissions.store import PermissionTracker

__all__ = ["PermissionTracker"]
