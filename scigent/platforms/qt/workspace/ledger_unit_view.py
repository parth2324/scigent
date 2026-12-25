"""The closed-unit drill-in pane: one closed contract unit's subgraph, in the ledger's own graph widget.

A closed contract ``unit`` is drawn COLLAPSED in the ledger drawer (one stack card, kind label
``CONTRACT · closed``). Left-clicking it opens the node view (``ledger_node_window``), which hosts this
pane in place of a member list. The pane is:

* a header: the contract's title, the unit's verdict tally as status dots (``Ledger.unit_tally``:
  met / unmet / unknown / open, coloured by ``theme.ledger_verdict_dot_color``), and a "Show
  superseded" toggle (refined criteria versions are history);
* a :class:`~scigent.platforms.qt.workspace.ledger.LedgerGraphView` — the SAME graph widget the drawer
  uses — fed with ``Ledger.unit_nodes(unit_id)``: the contract plus its graph-visible descendants with
  ``folded_into`` cleared, so they lay out as an ordinary tree;
* its own :class:`~scigent.platforms.qt.workspace.ledger.LedgerHoverCard` (hover = quick popup);
  LEFT-click opens a node through ``ledger_node_window.open_ledger_node``; RIGHT-click shows
  ``ledger_actions.build_ledger_node_menu`` (Fork from here / Ask about this / Jump to turn).

Live: with ``live=True`` it re-reads the ledger on ``workspaceChanged(session, "ledger")`` and redraws
only when the unit's own nodes changed (an async verdict landing re-colours a dot). Hosted by the node
window it runs with ``live=False`` and the window feeds :meth:`LedgerUnitView.set_ledger`.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QEvent, QPoint, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QHBoxLayout, QLabel, QStackedWidget, QVBoxLayout, QWidget

from scigent.platforms.qt.graph.hover import HOVER_DELAY_MS, HoverController
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.workers import run_async
from scigent.platforms.qt.workspace._common import EmptyState, error_text, icon_tool
from scigent.platforms.qt.workspace.ledger import LedgerGraphView, LedgerHoverCard, unit_summary

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade, Ledger, LedgerNode
    from scigent.platforms.qt.events import EventHub

logger = logging.getLogger(__name__)

#: The tally states in display order, with their words (``pending`` reads as "open").
TALLY_STATES: tuple[tuple[str, str], ...] = (
    ("met", "met"),
    ("unmet", "unmet"),
    ("unknown", "unknown"),
    ("pending", "open"),
)


def tally_html(tally: tuple[int, ...] | None, *, dark: bool | None = None) -> str:
    """The header's tally as status dots: ``● 2 met  ● 1 unmet  ● 1 open`` (zero counts left out)."""
    parts = []
    for (state, word), count in zip(TALLY_STATES, tally or (), strict=False):
        if int(count):
            dot = theme.ledger_verdict_dot_color(state, dark=dark).name()
            parts.append(f"<span style='color:{dot}'>●</span> {int(count)} {html.escape(word)}")
    if not parts:
        return f"<span style='color:{theme.palette(dark).muted}'>No criteria</span>"
    return "&nbsp;&nbsp;".join(parts)


class LedgerUnitView(QWidget):
    """One closed contract unit as a graph (see the module docstring)."""

    def __init__(
        self,
        core: CoreFacade,
        hub: EventHub,
        ledger: Ledger,
        unit_id: str,
        parent: QWidget | None = None,
        *,
        live: bool = True,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ledgerUnitView")
        self.core, self.hub = core, hub
        self.session_id = ledger.session_id
        self.unit_id = unit_id
        self.live = live
        self.ledger: Ledger = ledger
        self.nodes: tuple[LedgerNode, ...] = ()
        self.nodes_by_id: dict[str, LedgerNode] = {}
        self.tally: tuple[int, int, int, int] | None = None
        self._drawn_key: tuple[Any, ...] | None = None
        self._fresh = True
        self._reload_seq = 0
        self.node_windows: list[QWidget] = []
        #: test seam: how a context menu is shown (``QMenu.exec`` blocks)
        self.exec_menu: Callable[[Any, QPoint], Any] = lambda menu, pos: menu.exec(pos)

        # header ------------------------------------------------------------------------------------
        self.title = QLabel()
        self.title.setObjectName("ledgerUnitTitle")
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setWordWrap(True)
        f = self.title.font()
        f.setBold(True)
        self.title.setFont(f)
        self.tally_label = QLabel()
        self.tally_label.setObjectName("ledgerUnitTally")
        self.tally_label.setTextFormat(Qt.TextFormat.RichText)
        self.show_superseded = icon_tool(
            "Show superseded", "Show superseded criteria versions in this unit", ("history",), checkable=True
        )
        self.show_superseded.setObjectName("ledgerUnitShowSuperseded")
        self.zoom_fit = icon_tool("Fit", "Fit the whole unit (0)", ("fit",))
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(theme.SHAPE.space_sm)
        head.addWidget(self.title, 1)
        head.addWidget(self.tally_label)
        head.addWidget(self.show_superseded)
        head.addWidget(self.zoom_fit)

        # graph -------------------------------------------------------------------------------------
        self.view = LedgerGraphView()
        self.view.setObjectName("ledgerUnitGraph")
        self.view.setAccessibleName("Closed contract unit graph")
        self.empty = EmptyState("This unit has nothing to show.")
        self.stack = QStackedWidget()
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.view)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(theme.SHAPE.space_sm)
        lay.addLayout(head)
        lay.addWidget(self.stack, 1)
        self.setMinimumHeight(220)

        self.card = LedgerHoverCard(self)
        self.hover = HoverController(self.view, self.card, self._fill_card, delay_ms=HOVER_DELAY_MS)

        self.show_superseded.toggled.connect(lambda _c: self._redraw())
        self.zoom_fit.clicked.connect(self.view.fit_all)
        self.view.nodeClicked.connect(self.open_node)
        self.view.nodeContextRequested.connect(self.show_node_menu)
        if live:
            hub.workspaceChanged.connect(self._on_workspace_changed)
        hints = QGuiApplication.styleHints()
        if hints is not None and hasattr(hints, "colorSchemeChanged"):
            # A bound slot of this QObject (never a lambda capturing self): Qt drops the connection
            # when the pane is destroyed, so closed unit windows neither leak nor get called.
            hints.colorSchemeChanged.connect(self._on_color_scheme_changed)
        self.set_ledger(ledger)

    # ------------------------------------------------------------------ data
    def set_ledger(self, ledger: Ledger) -> None:
        """Adopt a ledger read; redraws only when this unit's nodes (or the toggle / scheme) changed."""
        if ledger.session_id != self.session_id:
            return
        self.ledger = ledger
        unit = ledger.node(self.unit_id)
        self.nodes = tuple(ledger.unit_nodes(self.unit_id)) if unit is not None else ()
        self.nodes_by_id = {n.node_id: n for n in self.nodes}
        self.tally, contract = unit_summary(ledger, unit) if unit is not None else (None, None)
        if unit is None:
            self.title.setText("This unit is no longer in the ledger.")
        else:
            self.title.setText((contract.title if contract is not None else "") or unit.title)
        self._redraw()

    def reload(self) -> None:
        self._reload_seq += 1
        seq = self._reload_seq
        run_async(
            self.core.get_ledger,
            self.session_id,
            on_result=lambda led: self.set_ledger(led) if seq == self._reload_seq else None,
            on_error=lambda exc: logger.debug("unit view reload failed: %s", error_text(exc)),
            context=self,
        )

    def _on_workspace_changed(self, session_id: str, aspect: str) -> None:
        if session_id == self.session_id and aspect == "ledger":
            self.reload()

    # ------------------------------------------------------------------ draw
    def _on_color_scheme_changed(self, _scheme: Any) -> None:
        self._redraw_safely()

    def _redraw_safely(self) -> None:
        try:
            self._redraw()
        except RuntimeError:  # the pane is being destroyed
            return

    def _redraw(self) -> None:
        dark = theme.is_dark()
        show = self.show_superseded.isChecked()
        key = (self.nodes, self.tally, show, dark)
        if key == self._drawn_key:
            return
        self._drawn_key = key
        self.tally_label.setText(tally_html(self.tally, dark=dark))
        self.show_superseded.setEnabled(any(n.status == "superseded" for n in self.nodes))
        lay = self.view.set_nodes(self.nodes, show_superseded=show, dark=dark)
        if self.card.isVisible() and self.card.node_id in self.nodes_by_id:
            self._fill_card(self.card.node_id)
        if not lay.positions:
            self.stack.setCurrentWidget(self.empty)
            return
        self.stack.setCurrentWidget(self.view)
        if self._fresh or self.view.untouched:
            self._fresh = False
            QTimer.singleShot(0, self._show_top_safely)  # after the stack has sized the view
            self.view.show_top()

    def _show_top_safely(self) -> None:
        try:
            self.view.show_top()
        except RuntimeError:
            return

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange):
            QTimer.singleShot(0, self._redraw_safely)
        super().changeEvent(event)

    def visible_node_ids(self) -> list[str]:
        return list(self.view.layout_result.positions)

    # ------------------------------------------------------------------ interaction
    def _node(self, node_id: str) -> LedgerNode | None:
        """The stored node (``folded_into`` intact) for an id drawn in this pane."""
        if node_id not in self.nodes_by_id:
            return None
        return self.ledger.node(node_id) or self.nodes_by_id[node_id]

    def open_node(self, node_id: str) -> QWidget | None:
        """LEFT-click: the node's own view (``ledger_node_window.open_ledger_node``)."""
        node = self._node(node_id)
        if node is None:
            return None
        self.view.set_selected({node_id}, current=node_id)
        self.card.hide()
        from scigent.platforms.qt.workspace.ledger_node_window import open_ledger_node

        window = open_ledger_node(self.core, self.hub, self.ledger, node, parent=self)
        if window is not None and window.isWindow():
            self.node_windows.append(window)
        return window

    def show_node_menu(self, node_id: str, global_pos: QPoint) -> Any:
        """RIGHT-click: Fork from here / Ask about this / Jump to turn (``ledger_actions``)."""
        node = self._node(node_id)
        if node is None:
            return None
        self.view.set_selected({node_id}, current=node_id)
        self.card.hide()
        from scigent.platforms.qt.workspace.ledger_actions import build_ledger_node_menu

        menu = build_ledger_node_menu(self.core, self.hub, self.ledger, node, self)
        self.exec_menu(menu, global_pos)
        return menu

    # ------------------------------------------------------------------ hover
    def show_hover(self, node_id: str) -> bool:
        """Pop the hover card for ``node_id`` (also the test entry point)."""
        return self.hover.show_now(node_id)

    def _fill_card(self, node_id: str) -> bool:
        node = self.nodes_by_id.get(node_id)
        if node is None:
            return False
        self.card.set_node(node)
        return True

    def hideEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        self.hover.hide()
        super().hideEvent(event)


__all__ = ["TALLY_STATES", "LedgerUnitView", "tally_html"]
