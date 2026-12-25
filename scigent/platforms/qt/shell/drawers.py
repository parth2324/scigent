"""The chat pane's on-demand side drawer (session-scoped panes as tabs) and its tab table.

Layout spec (TODO.md, user decision 2026-12-22): the drawer sits to the right of the transcript inside
the chat pane, is hidden by default, and opens from the View menu / shortcuts and from the one-line
delegation status. Opened items (files, subagent transcripts, ledger nodes) are tabs of the chat pane
(``center_tabs``), not drawer content. It is a purpose-built
pane (a ``QTabWidget`` in a ``QSplitter``), not a set of docks; nothing floats.

Panels stay modular: every widget still comes from the panel registry (``panels.PanelSpec``) and
:data:`SIDE_DRAWER_TABS` only says how registered panel ids are grouped into tabs. A tab whose panels
are all missing is skipped; a registered panel not named here gets a tab of its own (after the table's
tabs, in registry order), so a new workstream's panel appears without touching the shell.

Which tab is open and the drawer width are remembered GLOBALLY (not per session): the drawer is a
tool rack that follows the user from session to session, and every panel inside already follows the
active session itself. The one exception to "hidden by default" is the Ledger tab: it opens with a
new session (see ``main_window`` — one GLOBAL ``shell/ledgerPaneOpen`` choice, remembered when the user
closes it).

The drawer IS a ringed pane (:class:`~scigent.platforms.qt.panes.PaneFrame` on ``surface``): one ring
for the whole drawer, never per tab. Every hosted panel loses its scroll-area frames at insertion
(:func:`~scigent.platforms.qt.panes.flatten_scroll_areas`) so no square viewport shows in the card.

Collapsing (UI shell round D): the tab row's corner holds a hover-reveal ``collapse_button`` (``chevron_right``,
mirroring the rail's collapse chevron). It is invisible at rest but keeps its space, and shows while the
pointer is over the drawer or the button has keyboard focus. It emits ``closeRequested``; the main window
then shows a slim right-edge stub that brings the drawer back.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from PySide6.QtCore import QEvent, QObject, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QGraphicsOpacityEffect,
    QSplitter,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import chrome, panes
from scigent.platforms.qt.panels import PanelSpec
from scigent.platforms.qt.panes import PaneFrame
from scigent.platforms.qt.rendering import theme

Arrangement = Literal["split", "tabs"]


@dataclass(frozen=True, slots=True)
class DrawerTabSpec:
    id: str  # stable: persisted as the remembered tab
    title: str
    panels: tuple[str, ...]  # registered panel ids, top to bottom (split) or as inner tabs
    arrangement: Arrangement = "split"
    shortcut: str | None = None
    #: panels hidden inside the tab until asked for (e.g. child transcripts below the tree)
    on_demand: tuple[str, ...] = ()


SIDE_DRAWER_TABS: tuple[DrawerTabSpec, ...] = (
    # FIRST: every session has a ledger, and its tab is the one the drawer opens on for a new session
    # (``main_window.LEDGER_PANE_OPEN_KEY``; SESSION_LEDGER.md section 6).
    DrawerTabSpec("ledger", "Ledger", ("ledger",)),
    # what these panels OPEN (a subagent transcript, a file, a ledger node) is a tab of the chat pane
    # (``center_tabs``), not a drawer area: a drawer never holds an emptiable viewer
    DrawerTabSpec("subagents", "Subagents", ("subagents",)),
    DrawerTabSpec("files", "Files", ("files",)),
    DrawerTabSpec("artifacts", "Artifacts", ("artifacts",)),
)
# Shortcuts have ONE home: ``PanelSpec.shortcut``. A tab's shortcut is its first panel's; any other
# panel in the tab that has one gets a reveal shortcut of its own (:func:`panel_reveal_shortcuts`).


def build_tab_specs(
    specs: Sequence[PanelSpec], table: Sequence[DrawerTabSpec] = SIDE_DRAWER_TABS
) -> list[DrawerTabSpec]:
    """The drawer's tabs for the registered ``specs``: the table's (filtered) + one per unlisted panel."""
    by_id = {s.id: s for s in specs}
    tabs: list[DrawerTabSpec] = []
    listed: set[str] = set()
    for tab in table:
        ids = tuple(p for p in tab.panels if p in by_id)
        listed.update(tab.panels)
        if ids:
            shortcut = tab.shortcut or by_id[ids[0]].shortcut
            tabs.append(
                DrawerTabSpec(
                    tab.id, tab.title, ids, tab.arrangement, shortcut, tuple(p for p in tab.on_demand if p in ids)
                )
            )
    for spec in specs:
        if spec.id not in listed:
            tabs.append(DrawerTabSpec(spec.id, spec.title, (spec.id,), shortcut=spec.shortcut))
    return tabs


def panel_reveal_shortcuts(specs: Sequence[PanelSpec], tabs: Sequence[DrawerTabSpec]) -> dict[str, str]:
    """``panel id -> shortcut`` for panels whose shortcut is NOT their tab's (a second panel in a tab)."""
    tab_keys = {tab.shortcut for tab in tabs if tab.shortcut}
    hosted = {pid for tab in tabs for pid in tab.panels}
    return {s.id: s.shortcut for s in specs if s.shortcut and s.id in hosted and s.shortcut not in tab_keys}


class _TabPage(QWidget):
    """One drawer tab: a single panel, a vertical split of panels, or inner tabs."""

    def __init__(self, tab: DrawerTabSpec, widgets: Mapping[str, QWidget], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.tab = tab
        self.setObjectName(f"drawerTab.{tab.id}")
        self.widgets = {pid: widgets[pid] for pid in tab.panels}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.splitter: QSplitter | None = None
        self.inner_tabs: QTabWidget | None = None
        if len(self.widgets) == 1:
            layout.addWidget(next(iter(self.widgets.values())))
        elif tab.arrangement == "tabs":
            self.inner_tabs = QTabWidget(self)
            self.inner_tabs.setObjectName(f"drawerInnerTabs.{tab.id}")
            self.inner_tabs.setDocumentMode(True)
            for pid, w in self.widgets.items():
                self.inner_tabs.addTab(w, _panel_title(pid))
            layout.addWidget(self.inner_tabs)
        else:
            self.splitter = QSplitter(Qt.Orientation.Vertical, self)
            self.splitter.setObjectName(f"drawerSplit.{tab.id}")
            self.splitter.setChildrenCollapsible(False)
            self.splitter.setHandleWidth(theme.SHAPE.pane_gutter)
            self.splitter.setProperty("paneGutter", True)
            for pid, w in self.widgets.items():
                self.splitter.addWidget(w)
                if pid in tab.on_demand:
                    w.hide()
            n = len(self.widgets)
            self.splitter.setSizes([400 if i == 0 else 360 for i in range(n)])
            layout.addWidget(self.splitter)

    def reveal(self, panel_id: str) -> None:
        w = self.widgets.get(panel_id)
        if w is None:
            return
        if self.inner_tabs is not None:
            self.inner_tabs.setCurrentWidget(w)
        elif self.splitter is not None and w.isHidden():
            w.show()
            sizes = self.splitter.sizes()
            total = sum(sizes) or 700
            idx = self.splitter.indexOf(w)
            if idx >= 0:
                # give a newly revealed pane about half of the tab
                sizes = [
                    max(1, int(total * 0.45)) if i != idx else max(1, int(total * 0.55)) for i in range(len(sizes))
                ]
                self.splitter.setSizes(sizes)


def _panel_title(panel_id: str) -> str:
    return panel_id.replace("_", " ").title()


def style_close_button(button: QToolButton) -> None:
    """A drawer's hide button: the ``icon`` variant with the ``close`` glyph (re-run on a palette change)."""
    chrome.set_variant(button, "icon")
    button.setIcon(chrome.glyph_icon("close"))
    button.setText("")


#: The side drawer's collapse chevron: tooltip and accessible name (one home).
COLLAPSE_TOOLTIP = "Collapse the side panel (Ctrl+Alt+B)"
COLLAPSE_NAME = "Collapse side panel"


def style_collapse_button(button: QToolButton) -> None:
    """The side drawer's collapse button: the ``icon`` variant with ``chevron_right`` (palette changes re-run it)."""
    chrome.set_variant(button, "icon")
    button.setIcon(chrome.glyph_icon("chevron_right", role="muted", size=theme.SHAPE.glyph))
    button.setIconSize(QSize(theme.SHAPE.glyph, theme.SHAPE.glyph))
    button.setText("")


class SideDrawer(PaneFrame):
    """The tabbed on-demand drawer of the chat pane (see the module docstring)."""

    closeRequested = Signal()
    currentTabChanged = Signal(str)

    def __init__(
        self,
        tabs: Sequence[DrawerTabSpec],
        widgets: Mapping[str, QWidget],
        titles: Mapping[str, str] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent, fill_role="surface", rings=True)
        self.setObjectName("SideDrawer")
        self.tab_specs = list(tabs)
        self.tabs = QTabWidget(self)
        self.tabs.setTabBar(theme.make_accent_tab_bar(self.tabs))  # current tab: accent_fill tint
        self.tabs.setObjectName("SideDrawerTabs")
        self.tabs.setProperty("flatTabs", True)  # no pane frame / baseline (app stylesheet)
        # document mode draws a native base line across the top of the tab row; the app stylesheet's
        # flat-tab rules remove the pane frame instead (document mode stays the no-stylesheet fallback)
        self.tabs.setDocumentMode(os.environ.get(theme.NO_STYLESHEET_ENV, "").strip() == "1")
        # Seven tabs do not fit a 460 px drawer: scroll the strip instead of eliding every label
        # ("Led…", "Fi…"); the full titles stay readable and the Ledger tab is first.
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(Qt.TextElideMode.ElideNone)
        self.tabs.tabBar().setExpanding(False)
        self.pages: dict[str, _TabPage] = {}
        self.panel_tab: dict[str, str] = {}
        for tab in self.tab_specs:
            for pid in tab.panels:
                if pid in widgets:
                    panes.flatten_scroll_areas(widgets[pid])
            page = _TabPage(tab, widgets, self.tabs)
            if page.inner_tabs is not None and titles:
                for i, pid in enumerate(tab.panels):
                    page.inner_tabs.setTabText(i, titles.get(pid, _panel_title(pid)))
            self.pages[tab.id] = page
            index = self.tabs.addTab(page, tab.title)
            self.tabs.setTabToolTip(index, tab.title)
            for pid in tab.panels:
                self.panel_tab[pid] = tab.id
        collapse = QToolButton(self.tabs)
        collapse.setObjectName("SideDrawerCollapse")
        collapse.setAutoRaise(True)
        collapse.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        style_collapse_button(collapse)
        collapse.setAccessibleName(COLLAPSE_NAME)
        collapse.setToolTip(COLLAPSE_TOOLTIP)
        collapse.clicked.connect(self.closeRequested)
        self.tabs.setCornerWidget(collapse, Qt.Corner.TopRightCorner)
        self.collapse_button = collapse
        # hover-reveal: an opacity effect (not hide()) so the button keeps its space and stays focusable
        self._collapse_opacity = QGraphicsOpacityEffect(collapse)
        collapse.setGraphicsEffect(self._collapse_opacity)
        collapse.installEventFilter(self)
        self._hovered = False
        self._sync_collapse_reveal()
        self.tabs.currentChanged.connect(lambda _i: self.currentTabChanged.emit(self.current_tab_id()))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.tabs)

    @property
    def close_button(self) -> QToolButton:
        """Compatibility alias: the drawer's hide control is now :attr:`collapse_button`."""
        return self.collapse_button

    def collapse_revealed(self) -> bool:
        """Whether the collapse chevron is showing (pointer over the drawer, or the button has focus)."""
        return self._collapse_opacity.opacity() > 0.5

    def _sync_collapse_reveal(self) -> None:
        button = self.collapse_button
        shown = self._hovered or button.hasFocus()
        self._collapse_opacity.setOpacity(1.0 if shown else 0.0)

    def enterEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        self._hovered = True
        self._sync_collapse_reveal()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        self._hovered = False
        self._sync_collapse_reveal()
        super().leaveEvent(event)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        if obj is getattr(self, "collapse_button", None) and event.type() in (
            QEvent.Type.FocusIn,
            QEvent.Type.FocusOut,
        ):
            self._sync_collapse_reveal()
        return super().eventFilter(obj, event)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        if event.type() == QEvent.Type.ApplicationPaletteChange and hasattr(self, "collapse_button"):
            style_collapse_button(self.collapse_button)  # glyph colours follow the scheme
        super().changeEvent(event)

    def tab_ids(self) -> list[str]:
        return [t.id for t in self.tab_specs]

    def current_tab_id(self) -> str:
        page = self.tabs.currentWidget()
        return page.tab.id if isinstance(page, _TabPage) else ""

    def set_current(self, tab_id: str) -> bool:
        page = self.pages.get(tab_id)
        if page is None:
            return False
        self.tabs.setCurrentWidget(page)
        return True

    def reveal_panel(self, panel_id: str) -> str | None:
        """Make ``panel_id`` visible inside its tab and select that tab; returns the tab id."""
        tab_id = self.panel_tab.get(panel_id)
        if tab_id is None:
            return None
        self.set_current(tab_id)
        self.pages[tab_id].reveal(panel_id)
        return tab_id
