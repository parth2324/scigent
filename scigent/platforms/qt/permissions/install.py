""":func:`install_permission_ui`: wire the permission tracker, the chat cards and the tree badges into
a main window (one call from ``MainWindow.__init__``). Every hook is duck-typed: a window without a
chat view hook or a Subagents panel gets the parts it can host."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from PySide6.QtWidgets import QWidget

from scigent.platforms.qt.permissions.badges import PermissionBadgeBinder
from scigent.platforms.qt.permissions.cards import PermissionCardStack, short_id
from scigent.platforms.qt.permissions.store import PermissionTracker


@dataclass
class PermissionUi:
    tracker: PermissionTracker
    cards: PermissionCardStack
    badges: PermissionBadgeBinder | None


def _subagents_model(window: Any) -> Any:
    panels = getattr(window, "panels", None)
    panel = panels.get("subagents") if isinstance(panels, dict) else None
    return getattr(panel, "model", None)


def session_labeler(window: Any) -> Any:
    """``session id -> name``: a child's title from the Subagents model, a host session's rail title,
    else a short id."""
    model = _subagents_model(window)
    title_of = getattr(window, "session_title", None)

    def label(session_id: str) -> str:
        child = model.child(session_id) if model is not None and hasattr(model, "child") else None
        if child is not None and getattr(child, "title", ""):
            return str(child.title)
        if callable(title_of):
            try:
                title = title_of(session_id)
            except Exception:  # noqa: BLE001 - a missing session reads as its id
                title = None
            if title:
                return str(title)
        return short_id(session_id)

    return label


def install_permission_ui(window: Any) -> PermissionUi:
    core, hub = window.core, window.hub
    tracker = PermissionTracker(core, hub, window)
    label = session_labeler(window)
    chat = getattr(window, "chat", None)
    view = getattr(chat, "view", None)
    cards = PermissionCardStack(core, hub, tracker, window, label_of=label)
    hook = getattr(view, "add_banner_widget", None)
    if callable(hook):
        hook(cards)
    elif isinstance(chat, QWidget) and chat.layout() is not None:
        chat.layout().insertWidget(0, cards)
    show = getattr(chat, "show_message", None)
    if callable(show):
        cards.message.connect(lambda title, body: show(title, body, "warning"))
    model = _subagents_model(window)
    badges = (
        PermissionBadgeBinder(tracker, model) if model is not None and hasattr(model, "set_permission_badges") else None
    )
    return PermissionUi(tracker, cards, badges)
