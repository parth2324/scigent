"""Registers the research-workspace panels and viewer kinds (imported by ``panels.load_builtin_panels``).

Panel ids are stable keys: files, artifacts, ledger. The shell hosts them in the chat pane's on-demand
side drawer (``shell/drawers.SIDE_DRAWER_TABS``): Ledger (the session ledger graph, first; open by default
for a new session), Files (the folder tree), Artifacts. ``area`` / ``tabify_with`` are kept for
compatibility only; ``shortcut`` opens the panel's tab.

What those panels OPEN is a tab of the chat pane (``shell/center_tabs``), by item kind:
``file`` (key = workspace path, ``viewer.build_file_view``; Files, Artifacts, chat links) and
``ledger_node`` (key = node id, ``ledger_node_window.build_ledger_node_view``; a left-click in the Ledger).
"""

from __future__ import annotations

from PySide6.QtCore import Qt

from scigent.platforms.qt.panels import ItemKind, PanelSpec, register_item_kind, register_panel

LEFT = Qt.DockWidgetArea.LeftDockWidgetArea
RIGHT = Qt.DockWidgetArea.RightDockWidgetArea
FILE_ITEM_KIND = "file"
LEDGER_NODE_ITEM_KIND = "ledger_node"


def _files(core, hub):
    from scigent.platforms.qt.workspace.files import FilesPanel

    return FilesPanel(core, hub)


def _artifacts(core, hub):
    from scigent.platforms.qt.workspace.artifacts import ArtifactsPanel

    return ArtifactsPanel(core, hub)


def _ledger(core, hub):
    from scigent.platforms.qt.workspace.ledger import LedgerPanel

    return LedgerPanel(core, hub)


def _file_view(core, hub, owner_session_id, key):
    from scigent.platforms.qt.workspace.viewer import build_file_view

    return build_file_view(core, hub, owner_session_id, key)


def _file_title(key):
    from scigent.platforms.qt.workspace.viewer import file_title

    return file_title(key)


def _ledger_node_view(core, hub, owner_session_id, key):
    from scigent.platforms.qt.workspace.ledger_node_window import build_ledger_node_view

    return build_ledger_node_view(core, hub, owner_session_id, key)


WORKSPACE_PANELS: tuple[PanelSpec, ...] = (
    PanelSpec("files", "Files", _files, area=LEFT, order=10, shortcut="Ctrl+Shift+E"),
    PanelSpec("artifacts", "Artifacts", _artifacts, area=RIGHT, order=20, shortcut="Ctrl+Shift+A"),
    PanelSpec("ledger", "Ledger", _ledger, area=RIGHT, order=50, tabify_with="artifacts", shortcut="Ctrl+Shift+L"),
)

WORKSPACE_PANEL_IDS: tuple[str, ...] = tuple(spec.id for spec in WORKSPACE_PANELS)

WORKSPACE_ITEM_KINDS: tuple[ItemKind, ...] = (
    ItemKind(FILE_ITEM_KIND, "Workspace file", "open", _file_view, _file_title),
    ItemKind(LEDGER_NODE_ITEM_KIND, "Ledger node", "tree", _ledger_node_view),
)


def register() -> tuple[PanelSpec, ...]:
    """Register (idempotently) every workspace panel and viewer kind."""
    for spec in WORKSPACE_PANELS:
        register_panel(spec, replace=True)
    for kind in WORKSPACE_ITEM_KINDS:
        register_item_kind(kind)
    return WORKSPACE_PANELS


register()
