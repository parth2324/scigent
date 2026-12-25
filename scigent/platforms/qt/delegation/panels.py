"""Registers the delegation panel and viewer kind (imported by ``panels.load_builtin_panels``).

* ``subagents`` (panel) — activity strip + children / fan-out GRAPH growing to the right (or the List
  view, the tree) with stop / resume / open. On demand: the chat shows a one-line status
  (``status_line.DelegationStatusLine``, fed by ``activityChanged``) that opens it; the drawer is never
  opened automatically. The shell hosts it in the side drawer's "Subagents" tab.
* ``subagent`` (item kind) — an opened child transcript (``hub.openChildRequested``) is a TAB of the chat
  pane (``shell/center_tabs``), built by ``transcript.build_child_tab``; key = the child session id.
"""

from __future__ import annotations

from PySide6.QtCore import Qt

from scigent.platforms.qt.panels import ItemKind, PanelSpec, register_item_kind, register_panel

SUBAGENTS_PANEL_ID = "subagents"
#: The chat-pane tab kind of an opened child transcript.
SUBAGENT_ITEM_KIND = "subagent"


def _subagents_factory(core, hub):
    from scigent.platforms.qt.delegation.subagents_panel import SubagentsPanel

    return SubagentsPanel(core, hub)


def _child_tab(core, hub, owner_session_id, child_id):
    from scigent.platforms.qt.delegation.transcript import build_child_tab

    return build_child_tab(core, hub, owner_session_id, child_id)


SPECS: tuple[PanelSpec, ...] = (
    PanelSpec(
        id=SUBAGENTS_PANEL_ID,
        title="Subagents",
        factory=_subagents_factory,
        area=Qt.DockWidgetArea.RightDockWidgetArea,
        visible=False,  # on demand: the one-line delegation status / menu / shortcut opens its drawer tab
        group="delegation",
        order=10,
        shortcut="Ctrl+Shift+D",
    ),
)

ITEM_KINDS: tuple[ItemKind, ...] = (ItemKind(SUBAGENT_ITEM_KIND, "Subagent transcript", "view_graph", _child_tab),)


def register() -> None:
    """(Re-)register the panel and the item kind; idempotent (tests reset the registry between cases)."""
    for spec in SPECS:
        register_panel(spec, replace=True)
    for kind in ITEM_KINDS:
        register_item_kind(kind)


register()
