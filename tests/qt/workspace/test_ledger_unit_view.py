"""The closed-unit drill-in pane (``workspace.ledger_unit_view``): the unit's subgraph in the ledger's
own graph widget, its header (title, tally dots, Show superseded), hover / left / right click, and the
live reload. Offscreen; no core beyond a stub."""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QMenu, QWidget
from qt.workspace.ledger_v2_support import (
    C1,
    K1,
    K2,
    K3,
    R1,
    R2,
    SID,
    UNIT,
    V1,
    V2,
    VD1,
    units_nodes,
    v2_ledger,
    v2_node,
)

from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.workers import wait_for_pool
from scigent.platforms.qt.workspace.ledger import LedgerGraphView, LedgerHoverCard
from scigent.platforms.qt.workspace.ledger_unit_view import LedgerUnitView, tally_html


class StubCore:
    def __init__(self, ledger: Any) -> None:
        self.ledger = ledger
        self.reads = 0

    def get_ledger(self, session_id: str) -> Any:
        self.reads += 1
        return self.ledger


@pytest.fixture
def stubs(monkeypatch):
    """Stand-ins for the node window opener and the menu builder, recording their calls."""
    seen: dict[str, list[Any]] = {"window": [], "menu": []}
    win_mod = types.ModuleType("scigent.platforms.qt.workspace.ledger_node_window")
    act_mod = types.ModuleType("scigent.platforms.qt.workspace.ledger_actions")

    def open_ledger_node(core, hub, ledger, node, parent=None):
        seen["window"].append(node)
        return QWidget(None, Qt.WindowType.Window)

    def build_ledger_node_menu(core, hub, ledger, node, parent):
        seen["menu"].append(node)
        menu = QMenu(parent)
        menu.addAction("Fork from here")
        return menu

    win_mod.open_ledger_node = open_ledger_node
    act_mod.build_ledger_node_menu = build_ledger_node_menu
    monkeypatch.setitem(sys.modules, win_mod.__name__, win_mod)
    monkeypatch.setitem(sys.modules, act_mod.__name__, act_mod)
    return seen


def _view(qtbot, hub: EventHub, ledger: Any, *, live: bool = True) -> tuple[LedgerUnitView, StubCore]:
    core = StubCore(ledger)
    view = LedgerUnitView(core, hub, ledger, UNIT, live=live)
    qtbot.addWidget(view)
    view.resize(760, 520)
    view.show()
    qtbot.waitUntil(lambda: bool(view.view.items_by_id), timeout=3000)
    return view, core


def test_the_pane_reuses_the_ledger_graph_widget_with_the_contract_subtree(qtbot, hub: EventHub, shot) -> None:
    view, _core = _view(qtbot, hub, v2_ledger(units_nodes()))
    assert type(view.view) is LedgerGraphView and isinstance(view.card, LedgerHoverCard)
    # the contract and its visible descendants; verdicts hidden; superseded criteria v1 hidden by default
    assert set(view.visible_node_ids()) == {C1, V2, K1, K2, K3, R1, R2}
    assert VD1 not in view.view.items_by_id and UNIT not in view.view.items_by_id
    assert view.view.layout_result.parent[C1] is None  # folded_into cleared: the contract is the root
    assert view.title.text() == "Fit the lactate curve"
    shot(view, "ledger_unit_view")


def test_header_tally_dots_and_show_superseded(qtbot, hub: EventHub) -> None:
    view, _core = _view(qtbot, hub, v2_ledger(units_nodes()))
    text = view.tally_label.text()
    assert "1 met" in text and "1 unmet" in text and "1 open" in text and "unknown" not in text
    assert theme.ledger_verdict_dot_color("met").name() in text
    assert theme.ledger_verdict_dot_color("unmet").name() in text
    assert view.show_superseded.isEnabled()
    view.show_superseded.setChecked(True)
    assert V1 in view.view.items_by_id
    view.show_superseded.setChecked(False)
    assert V1 not in view.view.items_by_id


def test_tally_html_leaves_zero_counts_out() -> None:
    assert "No criteria" in tally_html((0, 0, 0, 0))
    out = tally_html((2, 0, 1, 0))
    assert "2 met" in out and "1 unknown" in out and "unmet" not in out and "open" not in out


def test_left_click_opens_the_stored_node_and_right_click_builds_the_menu(qtbot, hub: EventHub, stubs) -> None:
    view, _core = _view(qtbot, hub, v2_ledger(units_nodes()))
    view.open_node(C1)
    assert stubs["window"][-1].node_id == C1 and stubs["window"][-1].folded_into == UNIT  # the stored node
    with qtbot.waitSignal(view.view.nodeClicked, timeout=2000):
        view.view.nodeClicked.emit(K2)
    assert stubs["window"][-1].node_id == K2
    shown: list[Any] = []
    view.exec_menu = lambda menu, pos: shown.append(menu)
    view.view.nodeContextRequested.emit(K1, QPoint(4, 4))
    assert stubs["menu"][-1].node_id == K1 and [a.text() for a in shown[0].actions()] == ["Fork from here"]
    assert view.open_node("not-there") is None


def test_hover_card_shows_the_criterion_verdict(qtbot, hub: EventHub) -> None:
    view, _core = _view(qtbot, hub, v2_ledger(units_nodes()))
    assert view.show_hover(K2)
    header = view.card.header.text()
    assert "CRITERION" in header and "unmet" in header and theme.ledger_verdict_dot_color("unmet").name() in header


def test_live_reload_redraws_when_a_verdict_lands(qtbot, hub: EventHub) -> None:
    nodes = units_nodes()
    view, core = _view(qtbot, hub, v2_ledger(nodes))
    item = view.view.items_by_id[K3]
    assert item.verdict_color() == theme.ledger_verdict_dot_color(None)
    updated = tuple(
        v2_node(K3, V2, "criterion", title="Plot saved", verdict="met", t=5) if n.node_id == K3 else n for n in nodes
    )
    core.ledger = v2_ledger(updated, revision=2)
    hub.workspaceChanged.emit(SID, "ledger")
    qtbot.waitUntil(lambda: "2 met" in view.tally_label.text(), timeout=3000)
    assert view.view.items_by_id[K3].verdict_color() == theme.ledger_verdict_dot_color("met")
    # another session's event or another aspect does not re-read
    reads = core.reads
    hub.workspaceChanged.emit("other", "ledger")
    hub.workspaceChanged.emit(SID, "files")
    assert core.reads == reads
    wait_for_pool(5000)


def test_hosted_pane_does_not_listen_and_a_removed_unit_says_so(qtbot, hub: EventHub) -> None:
    view, core = _view(qtbot, hub, v2_ledger(units_nodes()), live=False)
    hub.workspaceChanged.emit(SID, "ledger")
    assert core.reads == 0
    view.set_ledger(v2_ledger(tuple(n for n in units_nodes() if n.node_id != UNIT), revision=3))
    assert view.title.text() == "This unit is no longer in the ledger."
    assert view.stack.currentWidget() is view.empty


def test_scheme_connection_is_dropped_when_the_pane_is_destroyed(qtbot, hub: EventHub) -> None:
    """Each closed-unit window used to leave a lambda capturing the pane on the app-wide
    ``colorSchemeChanged`` signal, called on every later scheme change after the widget was deleted."""
    import shiboken6
    from PySide6.QtCore import SIGNAL
    from PySide6.QtGui import QGuiApplication

    hints = QGuiApplication.styleHints()
    if hints is None or not hasattr(hints, "colorSchemeChanged"):
        pytest.skip("no colorSchemeChanged on this Qt")
    sig = SIGNAL("colorSchemeChanged(Qt::ColorScheme)")
    base = hints.receivers(sig)
    for _ in range(3):
        ledger = v2_ledger(units_nodes())
        view = LedgerUnitView(StubCore(ledger), hub, ledger, UNIT, live=False)
        assert hints.receivers(sig) == base + 1
        shiboken6.delete(view)
        del view
    assert hints.receivers(sig) == base
