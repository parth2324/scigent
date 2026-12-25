"""Subagents-tree badges for nodes waiting on a permission request.

:class:`PermissionBadgeBinder` keeps ``ChildTreeModel.set_permission_badges`` in step with the
:class:`~.store.PermissionTracker`: every requesting node below the model's root session gets a badge
(the graph card's pill and the list's Status column). The host session itself has no node: its
requests are the chat cards.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QObject

from scigent.platforms.qt.contracts import PermissionPrompt
from scigent.platforms.qt.permissions.store import PermissionTracker

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.delegation.model import ChildTreeModel

USER_BADGE = "Permission"
PARKED_BADGE = "Permission (parked)"


def badge_text(prompt: PermissionPrompt) -> str:
    """``Permission`` (the user must answer), else which ancestor is deciding."""
    if prompt.status == "parked":
        return PARKED_BADGE
    if prompt.asks_user:
        return USER_BADGE
    chain = prompt.chain
    if chain and prompt.routed_to == chain[0]:
        return "Asking host"
    if len(chain) >= 2 and prompt.routed_to == chain[-2]:
        return "Asking parent"
    return "Asking ancestor"


def badges_for(prompts: list[PermissionPrompt], root_session: str) -> dict[str, str]:
    """Child id -> badge for every request below ``root_session``; a user-routed request wins over an
    agent-routed one on the same node (the user is the one who must act)."""
    out: dict[str, str] = {}
    for p in prompts:
        if not root_session or p.session_id == root_session or root_session not in p.chain:
            continue
        text = badge_text(p)
        if out.get(p.session_id) != USER_BADGE:
            out[p.session_id] = text
    return out


class PermissionBadgeBinder(QObject):
    def __init__(self, tracker: PermissionTracker, model: ChildTreeModel, parent: QObject | None = None) -> None:
        super().__init__(parent or model)
        self.tracker = tracker
        self.model = model
        tracker.changed.connect(self.apply)
        model.modelReset.connect(self.apply)
        self.apply()

    def apply(self) -> None:
        self.model.set_permission_badges(badges_for(self.tracker.prompts(), self.model.root_session))
