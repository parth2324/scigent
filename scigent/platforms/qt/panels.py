"""Panel registry: the modular unit of the main window's layout.

A workstream contributes a panel by calling :func:`register_panel` at import time of its
``panels`` module (listed in :data:`BUILTIN_PANEL_MODULES`). The shell calls
:func:`load_builtin_panels` once and builds one widget per :class:`PanelSpec`. Since the v2 layout
(2026-12-22) the shell hosts them as tabs of the chat pane's side drawer: ``shell/drawers.py``'s
``SIDE_DRAWER_TABS`` groups panel ids into tabs and a panel it does not list gets a tab of its own.
``spec.shortcut`` is the ONLY home of a panel shortcut: a tab uses its first panel's, and any other
panel with one gets a reveal shortcut (``drawers.panel_reveal_shortcuts``). ``area`` / ``tabify_with``
/ ``visible`` are kept for compatibility but no longer place anything; ``object_name`` stays the
panel's stable name.

Panels get the core and the hub only. They learn which session is shown from
``hub.activeSessionChanged`` / ``hub.active_session_id`` and request cross-panel navigation with
``hub.request_open_file`` / ``hub.request_open_child`` — never by importing another panel.

Viewer kinds (2026-12-23): what opens as a TAB of the chat pane (``shell/center_tabs.CenterTabs``) — a
subagent transcript, a workspace file, a ledger node — is registered here as an :class:`ItemKind` by
the workstream that owns the viewer (:func:`register_item_kind`). The shell builds a viewer from its
kind when an item is opened through the hub or restored from a saved tab set, so it never imports the
viewer modules itself.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt

if TYPE_CHECKING:  # pragma: no cover
    from PySide6.QtWidgets import QWidget

    from scigent.platforms.qt.contracts import CoreFacade
    from scigent.platforms.qt.events import EventHub

logger = logging.getLogger(__name__)

PanelFactory = Callable[["CoreFacade", "EventHub"], "QWidget"]

DockArea = Qt.DockWidgetArea

#: Modules whose import registers the built-in panels. A missing module is skipped with a log line
#: (so the shell runs while workstreams are still landing); an exception INSIDE one propagates.
BUILTIN_PANEL_MODULES: tuple[str, ...] = (
    "scigent.platforms.qt.delegation.panels",
    "scigent.platforms.qt.workspace.panels",
)


@dataclass(frozen=True, slots=True)
class PanelSpec:
    id: str  # stable, dotted-free slug: "subagents", "files", "ledger" ... (persisted layout key)
    title: str
    factory: PanelFactory
    area: Qt.DockWidgetArea = Qt.DockWidgetArea.RightDockWidgetArea
    visible: bool = True  # default visibility before any saved layout exists
    group: str = "workspace"  # View-menu section: "delegation" | "workspace" | ...
    order: int = 100  # sort key within the area (tabified in this order)
    tabify_with: str | None = None  # id of a panel to tabify with by default
    shortcut: str | None = None  # View-menu toggle shortcut, e.g. "Ctrl+Shift+F"

    @property
    def object_name(self) -> str:
        return f"dock.{self.id}"


_REGISTRY: dict[str, PanelSpec] = {}


def register_panel(spec: PanelSpec, *, replace: bool = False) -> PanelSpec:
    if not spec.id or "." in spec.id or " " in spec.id:
        raise ValueError(f"invalid panel id {spec.id!r}")
    if spec.id in _REGISTRY and not replace:
        raise ValueError(f"panel {spec.id!r} already registered")
    _REGISTRY[spec.id] = spec
    return spec


def unregister_panel(panel_id: str) -> None:
    _REGISTRY.pop(panel_id, None)


def get_panel(panel_id: str) -> PanelSpec | None:
    return _REGISTRY.get(panel_id)


def panels() -> list[PanelSpec]:
    """All registered panels in a stable order (group, order, id)."""
    return sorted(_REGISTRY.values(), key=lambda s: (s.group, s.order, s.id))


def load_builtin_panels(modules: tuple[str, ...] = BUILTIN_PANEL_MODULES) -> list[PanelSpec]:
    for name in modules:
        try:
            importlib.import_module(name)
        except ModuleNotFoundError as exc:
            if exc.name != name:  # a real missing dependency inside the module — surface it
                raise
            logger.info("panel module %s not present yet; skipping", name)
    return panels()


#: ``build(core, hub, owner_session_id, key) -> widget | None`` (None: the item cannot be shown).
ItemBuilder = Callable[["CoreFacade", "EventHub", str, str], "QWidget | None"]


@dataclass(frozen=True, slots=True)
class ItemKind:
    """A kind of item that opens as a chat-pane tab (see the module docstring).

    ``key`` identifies one item of the kind within its owner session (a child id, a workspace path, a
    ledger node id); ``title(key)`` is the tab's title until the viewer reports a better one
    (an optional ``titleChanged(str)`` signal on the widget). ``glyph`` names a ``chrome`` glyph.
    A viewer may also expose ``itemMissing()``: emitted when a RESTORED item turns out to be gone.
    """

    kind: str
    label: str  # "Subagent", "File", ... (tooltips)
    glyph: str
    build: ItemBuilder
    title: Callable[[str], str] = str


_ITEM_KINDS: dict[str, ItemKind] = {}


def register_item_kind(spec: ItemKind) -> ItemKind:
    """Register (or replace) a viewer kind; idempotent per ``spec.kind``."""
    if not spec.kind or ":" in spec.kind:
        raise ValueError(f"invalid item kind {spec.kind!r}")
    _ITEM_KINDS[spec.kind] = spec
    return spec


def item_kind(kind: str) -> ItemKind | None:
    return _ITEM_KINDS.get(kind)


def _reset_for_tests() -> None:
    _REGISTRY.clear()
