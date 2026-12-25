"""The session-ledger graph panel: downward layout, theme colours, hover card, click intents, live refresh.

SESSION_LEDGER.md section 6 (qt-graph). The node window and the context menu are the qt-window-core
workstream's (``ledger_node_window`` / ``ledger_actions``); here they are stand-ins, so these tests
pin the INTENTS (left-click → open window, right-click → menu) and the call contract.
"""

from __future__ import annotations

import random
import sys
import time
import types
from typing import Any

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractScrollArea, QLabel, QMenu, QScrollBar, QWidget

from scigent.platforms.qt.contracts import Ledger, LedgerNode
from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.graph.hover import ELLIPSIS
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.workers import wait_for_pool
from scigent.platforms.qt.workspace import ledger as lg
from scigent.platforms.qt.workspace._common import wait_for_workspace_pools
from scigent.platforms.qt.workspace.ledger import BOX_H, BOX_W, LedgerPanel, layout_ledger, provenance_text


def _lum(c: QColor) -> float:
    def chan(v: int) -> float:
        x = v / 255
        return x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4

    return 0.2126 * chan(c.red()) + 0.7152 * chan(c.green()) + 0.0722 * chan(c.blue())


def contrast(a: str, b: str) -> float:
    la, lb = sorted((_lum(QColor(a)), _lum(QColor(b))), reverse=True)
    return (la + 0.05) / (lb + 0.05)


SID = "sess_ledger"
T0 = 1_766_400_000.0


def node(
    nid: str,
    parent: str | None = None,
    kind: str = "note",
    status: str = "active",
    title: str | None = None,
    detail: str = "",
    *,
    source_kind: str = "turn",
    source_ref: str | None = None,
    turn: int | None = 1,
    message: int | None = 10,
    t: float = 0.0,
    superseded_by: str | None = None,
    folded_into: str | None = None,
) -> Any:
    return LedgerNode(
        node_id=nid,
        parent_id=parent,
        kind=kind,
        status=status,
        title=title or f"{kind} {nid}",
        detail=detail,
        source_kind=source_kind,
        source_ref=source_ref,
        session_id=SID,
        turn_id=turn,
        message_id=message,
        message_uuid=None,
        created_at=T0 + t,
        updated_at=T0 + t,
        superseded_by=superseded_by,
        folded_into=folded_into,
    )


def nid(i: int) -> str:
    return f"{i:010x}"


def sample_nodes() -> tuple[Any, ...]:
    g1, g2 = nid(1), nid(2)
    return (
        node(g1, None, "goal", title="Find why lactate rises in the severe sepsis arm", detail="User ask, turn 1."),
        node(nid(3), g1, "question", title="Is the severe arm underpowered?"),
        node(nid(4), g1, "decision", "resolved", title="Use a logistic growth fit, not linear"),
        node(
            nid(5),
            nid(4),
            "fact",
            title="Lactate rises 1.5x between hour 0 and hour 6 in the severe arm",
            detail="Mean 2.1 to 3.2 mmol/L (n=41). Source: results.csv, columns lac_0 and lac_6.\n" * 3,
            source_kind="turn",
            source_ref="ledger:op_7",
            turn=3,
            message=118,
            t=120,
        ),
        node(nid(6), nid(4), "fact", "superseded", title="Lactate doubles (old claim)", superseded_by=nid(5)),
        node(
            nid(7),
            nid(4),
            "artifact",
            title="figures/growth_curve.png",
            detail="figures/growth_curve.png",
            source_kind="file",
            source_ref="file:figures/growth_curve.png",
        ),
        node(g2, None, "goal", title="Draft the summary for the PI"),
        *(
            # source "turn": legacy tool-sourced nodes are hidden from the graph (Ledger.graph_visible)
            node(nid(10 + i), g2, "result", title=f"run_python succeeded ({i})", source_kind="turn", turn=4 + i)
            for i in range(6)
        ),
    )


def make_ledger(nodes: tuple[Any, ...], revision: int = 1, session: str = SID) -> Any:
    return Ledger(
        session_id=session,
        revision=revision,
        nodes=nodes,
        total=len(nodes),
        active_total=sum(1 for n in nodes if n.status == "active"),
    )


class StubCore:
    """Just the facade methods the panel calls (the fake core's ledger is qt-window-core's)."""

    def __init__(self) -> None:
        self.ledgers: dict[str, Any] = {SID: make_ledger(sample_nodes())}
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def get_ledger(self, session_id: str) -> Any:
        self.calls.append(("get_ledger", (session_id,), {}))
        return self.ledgers.get(session_id) or make_ledger((), 0, session_id)

    def add_ledger_node(self, session_id: str, **kw: Any) -> Any:
        self.calls.append(("add_ledger_node", (session_id,), kw))
        cur = self.ledgers[session_id]
        new = node(nid(999), kw.get("parent_id"), kw.get("kind", "note"), title=kw["title"], source_kind="user")
        self.ledgers[session_id] = make_ledger((*cur.nodes, new), cur.revision + 1)
        return new


@pytest.fixture
def stub_core() -> StubCore:
    return StubCore()


@pytest.fixture
def panel(qtbot, hub: EventHub, stub_core: StubCore):
    hub.set_active_session(SID)
    p = LedgerPanel(stub_core, hub)
    qtbot.addWidget(p)
    p.resize(760, 560)
    p.show()
    qtbot.waitUntil(lambda: p.ledger is not None and bool(p.view.items_by_id), timeout=3000)
    yield p
    wait_for_workspace_pools(5000)
    wait_for_pool(5000)


@pytest.fixture
def window_stubs(monkeypatch):
    """Stand-ins for qt-window-core's builders, recording how the panel calls them."""
    seen: dict[str, list[Any]] = {"window": [], "menu": []}
    win_mod = types.ModuleType("scigent.platforms.qt.workspace.ledger_node_window")
    act_mod = types.ModuleType("scigent.platforms.qt.workspace.ledger_actions")

    def open_ledger_node(core, hub, ledger, node, parent=None):
        seen["window"].append((core, hub, ledger, node, parent))
        w = QWidget(None, Qt.WindowType.Window)
        w.setWindowTitle(node.title)
        return w

    def build_ledger_node_menu(core, hub, ledger, node, parent):
        seen["menu"].append((core, hub, ledger, node, parent))
        menu = QMenu(parent)
        for text in ("Fork from here", "Ask about this", "Jump to turn"):
            menu.addAction(text)
        return menu

    win_mod.open_ledger_node = open_ledger_node
    act_mod.build_ledger_node_menu = build_ledger_node_menu
    monkeypatch.setitem(sys.modules, win_mod.__name__, win_mod)
    monkeypatch.setitem(sys.modules, act_mod.__name__, act_mod)
    return seen


# ------------------------------------------------------------------------------------------ layout
def _overlaps(lay) -> list[tuple[str, str]]:
    boxes = sorted(lay.positions.items(), key=lambda kv: (kv[1][1], kv[1][0]))
    bad = []
    for i, (a, (ax, ay)) in enumerate(boxes):
        for b, (bx, by) in boxes[i + 1 :]:
            if by >= ay + BOX_H:
                break
            if ax < bx + BOX_W and bx < ax + BOX_W and ay < by + BOX_H and by < ay + BOX_H:
                bad.append((a, b))
    return bad


def test_layout_is_downward_parent_centred_and_in_seq_order() -> None:
    nodes = sample_nodes()
    lay = layout_ledger(nodes)
    pos = lay.positions
    g1, g2 = nid(1), nid(2)
    assert pos[g1][1] == pos[g2][1] == 0.0  # roots on top
    assert pos[g1][0] < pos[g2][0]  # roots in seq order
    for n in nodes:
        if n.node_id in pos and n.parent_id:
            assert pos[n.node_id][1] > pos[n.parent_id][1], n.node_id  # children strictly below
    kids = [nid(3), nid(4)]
    assert pos[kids[0]][0] < pos[kids[1]][0]
    mid = (pos[kids[0]][0] + pos[kids[-1]][0]) / 2
    assert abs(pos[g1][0] - mid) < 1.0  # parent centred over its children
    assert _overlaps(lay) == []
    assert lay.width > 0 and lay.height >= 2 * BOX_H


def test_superseded_hidden_by_default_and_children_reattach() -> None:
    a, b, c = nid(1), nid(2), nid(3)
    nodes = (node(a, None, "goal"), node(b, a, "fact", "superseded", superseded_by=c), node(c, b, "note"))
    lay = layout_ledger(nodes)
    assert set(lay.positions) == {a, c} and lay.hidden == 1
    assert lay.parent[c] == a and lay.depth[c] == 1  # re-attached to the nearest shown ancestor
    full = layout_ledger(nodes, show_superseded=True)
    assert set(full.positions) == {a, b, c} and full.depth[c] == 2


def test_many_leaf_children_stack_in_a_grid() -> None:
    nodes = sample_nodes()
    lay = layout_ledger(nodes)
    leaves = [nid(10 + i) for i in range(6)]
    rows = {lay.positions[x][1] for x in leaves}
    cols = {lay.positions[x][0] for x in leaves}
    assert len(rows) == 2 and len(cols) == 3  # 6 results → 3 columns x 2 rows, not one 6-wide row
    assert all(grid for p, c, grid in lay.edges if c in leaves)
    assert _overlaps(lay) == []


def test_unknown_parent_and_empty_ledgers_do_not_break_layout() -> None:
    lay = layout_ledger((node(nid(1), nid(77)),))  # parent outside a truncated view → a root
    assert lay.positions[nid(1)] == (0.0, 0.0)
    empty = layout_ledger(())
    assert empty.positions == {} and empty.width == 0.0


def random_ledger(n: int, seed: int = 7) -> tuple[Any, ...]:
    rng = random.Random(seed)
    kinds = ("goal", "question", "decision", "fact", "result", "artifact", "note")
    out: list[Any] = []
    depth: dict[str, int] = {}
    for i in range(n):
        if i % 40 == 0 or not out:
            parent = None
        else:
            cands = [x for x in out[-30:] if depth[x.node_id] < 6]
            parent = rng.choice(cands).node_id if cands else None
        k = "goal" if parent is None else rng.choice(kinds[1:])
        st = rng.choices(("active", "resolved", "superseded"), (6, 3, 1))[0]
        nd = node(nid(i + 1), parent, k, st, title=f"{k} number {i} with a longer title to wrap", t=i)
        depth[nd.node_id] = 0 if parent is None else depth[parent] + 1
        out.append(nd)
    return tuple(out)


def test_three_hundred_nodes_lay_out_without_overlap_quickly() -> None:
    nodes = random_ledger(300)
    t = time.perf_counter()
    lay = layout_ledger(nodes, show_superseded=True)
    assert time.perf_counter() - t < 0.2
    assert len(lay.positions) == 300 and _overlaps(lay) == []


# ------------------------------------------------------------------------------------------ colours
def test_node_colours_come_from_the_theme_and_stay_readable(qapp) -> None:
    for dark in (False, True):
        t = theme.palette(dark)
        borders = set()
        for kind in ("goal", "question", "decision", "fact", "result", "artifact", "note"):
            for status in ("active", "resolved", "superseded"):
                fill, border, text = theme.ledger_node_colors(kind, status, dark=dark)
                need = 4.0 if status == "superseded" else 4.5  # superseded text is the muted role
                assert contrast(text.name(), fill.name()) >= need, (dark, kind, status)
            borders.add(theme.ledger_node_colors(kind, "active", dark=dark)[1].name())
        assert len(borders) == 7  # each kind has its own hue
        assert theme.ledger_kind_color("goal", dark=dark).name().upper() == t.accent  # label keeps the hue
        q = theme.ledger_node_colors("question", "active", dark=dark)[1]
        assert q == theme.ledger_kind_color("question", dark=dark)  # an open question stays loud
        assert theme.ledger_node_colors("fact", "active", dark=dark)[1] != theme.ledger_kind_color("fact", dark=dark)
        sup = theme.ledger_node_colors("goal", "superseded", dark=dark)
        assert sup[0].name().upper() == t.surface and sup[2].name().upper() == t.muted
    assert theme.ledger_kind_color("bogus", dark=False).name().upper() == theme.LIGHT.muted  # unknown kind: neutral


# ------------------------------------------------------------------------------------------ panel
def test_panel_draws_the_graph_with_a_summary(panel: LedgerPanel, shot) -> None:
    assert panel.stack.currentWidget() is panel.page and panel.graph_stack.currentWidget() is panel.view
    nodes = sample_nodes()
    shown = {n.node_id for n in nodes if n.status != "superseded"}
    assert set(panel.visible_node_ids()) == shown
    assert "13 nodes" in panel.summary.text() and "1 superseded hidden" in panel.summary.text()
    item = panel.view.items_by_id[nid(1)]
    assert item.pos().y() == 0.0 and panel.view.items_by_id[nid(5)].pos().y() > item.pos().y()
    shot(panel, "ledger_graph_light")


def test_show_superseded_toggle(panel: LedgerPanel) -> None:
    assert nid(6) not in panel.view.items_by_id
    panel.show_superseded.setChecked(True)
    assert nid(6) in panel.view.items_by_id
    assert "superseded hidden" not in panel.summary.text()
    panel.show_superseded.setChecked(False)
    assert nid(6) not in panel.view.items_by_id


def test_toolbar_is_borderless_icon_buttons(panel: LedgerPanel) -> None:
    """Every ledger toolbar control is a glyph-only ``icon`` button: words live in tooltip + a11y name."""
    from PySide6.QtCore import QSize
    from PySide6.QtWidgets import QToolButton

    buttons = {
        "Export…": panel.export_button,
        "Show superseded": panel.show_superseded,
        "Zoom out": panel.zoom_out,
        "Zoom in": panel.zoom_in,
        "Fit": panel.zoom_fit,
    }
    side = theme.SHAPE.icon_button
    for name, b in buttons.items():
        assert b.property("variant") == "icon", name
        assert b.accessibleName() == name and b.toolTip(), name
        assert b.size() == QSize(side, side) or b.minimumSize() == QSize(side, side), name
        if b.property("scigentGlyph"):  # a glyph is drawn: icon only, no text label
            assert not b.icon().isNull() and b.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonIconOnly, name
    # every action draws its OWN glyph: no look-alike stand-in (a "copy" sheet read as Copy, "send" as Send)
    own = {"Export…": "export", "Show superseded": "history"}
    own |= {"Zoom out": "minus", "Zoom in": "plus", "Fit": "fit"}
    for name, b in buttons.items():
        assert not b.icon().isNull() and str(b.property("scigentGlyph")).split("|")[0] == own[name], name
    assert "(-)" in panel.zoom_out.toolTip() and "(0)" in panel.zoom_fit.toolTip()
    assert panel.show_superseded.isCheckable()
    # one glyph per action: no two buttons look alike
    glyphs = [str(b.property("scigentGlyph")).split("|")[0] for b in buttons.values() if b.property("scigentGlyph")]
    assert len(glyphs) == len(set(glyphs))
    assert isinstance(panel.export_button, QToolButton) and panel.export_button.text() == "Export…"


def test_empty_ledger_and_no_session(qtbot, hub: EventHub, stub_core: StubCore) -> None:
    stub_core.ledgers[SID] = make_ledger((), 0)
    hub.set_active_session(SID)
    p = LedgerPanel(stub_core, hub)
    qtbot.addWidget(p)
    p.show()
    qtbot.waitUntil(lambda: p.ledger is not None, timeout=3000)
    assert p.stack.currentWidget() is p.page  # the toolbar stays usable
    assert p.graph_stack.currentWidget() is p.graph_empty and "empty" in p.graph_empty.text()
    hub.set_active_session("")
    assert p.stack.currentWidget() is p.empty and "Select a session" in p.empty.text()
    wait_for_workspace_pools(5000)


def test_live_refresh_on_ledger_events_keeps_zoom(qtbot, panel: LedgerPanel, stub_core: StubCore, hub) -> None:
    panel.view.set_zoom(1.5)
    before = len(panel.view.items_by_id)
    cur = stub_core.ledgers[SID]
    stub_core.ledgers[SID] = make_ledger((*cur.nodes, node(nid(500), nid(3), "fact", title="New fact")), 2)
    hub.workspaceChanged.emit(SID, "ledger")
    qtbot.waitUntil(lambda: nid(500) in panel.view.items_by_id, timeout=3000)
    assert len(panel.view.items_by_id) == before + 1
    assert abs(panel.view.zoom() - 1.5) < 1e-6  # the user's zoom survives a refresh
    hub.workspaceChanged.emit(SID, "files")  # other aspects are ignored
    n_calls = sum(1 for c in stub_core.calls if c[0] == "get_ledger")
    qtbot.wait(300)
    assert sum(1 for c in stub_core.calls if c[0] == "get_ledger") == n_calls


def test_unchanged_revision_is_not_redrawn(panel: LedgerPanel) -> None:
    item = panel.view.items_by_id[nid(1)]
    panel.show_ledger(panel.ledger)
    assert panel.view.items_by_id[nid(1)] is item


def _no_scroll_bars(card: QWidget) -> bool:
    return not any(sb.isVisible() for sb in card.findChildren(QAbstractScrollArea)) and not any(
        sb.isVisible() for sb in card.findChildren(QScrollBar)
    )


def test_hover_card_long_detail_is_trimmed_not_scrolled(qtbot) -> None:
    card = lg.LedgerHoverCard()
    qtbot.addWidget(card)
    long_detail = "\n".join(f"line {i}: " + "lactate rises with workload " * 6 for i in range(80))
    long_detail += "\n" + "x" * 900  # one unbreakable token wider than any card
    card.set_node(node(nid(1), kind="fact", title="Long " * 40, detail=long_detail))
    card.show_at(QPoint(40, 40))
    assert _no_scroll_bars(card)
    assert card.truncated and card.full_detail == long_detail
    assert card.detail.text().endswith(ELLIPSIS)
    assert "click the node for the full view" in card.footer.text()
    assert card.width() <= card.MAX_W and card.height() <= card.MAX_H
    assert card.detail.height() <= card.MAX_DETAIL_H + 4
    # nothing is clipped: every label gets at least the height its text needs at its width
    for lab in (card.header, card.detail, card.footer):
        assert lab.height() >= lab.heightForWidth(lab.width()) - 1
    card.hide()


def test_hover_card_kind_label_reads_at_4_5_to_1_in_every_palette(qtbot) -> None:
    """The bold KIND label is small text on the tooltip fill: >= 4.5:1 for every kind, both schemes,
    every palette variant (light ``fact`` / ``result`` hues were 4.19 / 3.83 on white)."""
    import re

    card = lg.LedgerHoverCard()
    qtbot.addWidget(card)
    was = theme.active_palette_name()
    try:
        for variant in (None, *theme.available_palettes()):
            theme.apply_palette_variant(variant)
            for dark in (False, True):
                t = theme.palette(dark)
                for kind in theme.LEDGER_KIND_ROLES:
                    ink = theme.ledger_kind_text_color(kind, dark=dark).name()
                    for bg in (t.tooltip, t.window_base):
                        assert contrast(ink, bg) >= 4.5, (variant, dark, kind, ink, bg)
        theme.apply_palette_variant(None)
        card.set_node(node(nid(1), kind="fact", title="A fact"))
        shown = re.search(r"color:(#[0-9a-fA-F]{6})'><b>FACT", card.header.text())
        assert shown and shown.group(1).lower() == theme.ledger_kind_text_color("fact").name().lower()
    finally:
        theme.apply_palette_variant(was)


def test_hover_card_short_content_shrinks(qtbot) -> None:
    card = lg.LedgerHoverCard()
    qtbot.addWidget(card)
    card.set_node(node(nid(1), kind="fact", title="Long " * 40, detail="word " * 400))
    big_w, big_h = card.width(), card.sizeHint().height()
    card.set_node(node(nid(2), kind="fact", title="Tiny", detail="ok"))
    card.show_at(QPoint(40, 40))
    assert _no_scroll_bars(card) and not card.truncated
    assert card.detail.text() == "ok"
    assert card.width() < big_w and card.height() < big_h
    assert card.MIN_W <= card.width() <= card.MAX_W
    assert "Click to open" in card.footer.text()
    card.hide()


def test_hover_card_shows_full_detail_provenance_and_times(qtbot, panel: LedgerPanel, shot) -> None:
    target = nid(5)
    assert panel.show_hover(target)
    card = panel.card
    assert card.isVisible() and card.node_id == target
    full = next(n for n in panel.ledger.nodes if n.node_id == target)
    assert card.full_detail == full.detail and not card.truncated  # short: shown whole
    assert card.detail.text().split() == full.detail.split()  # hard-wrapped, same words
    footer = card.footer.text()
    assert "turn" in footer and "ledger:op_7" in footer and "turn 3" in footer and "message 118" in footer
    assert "Created" in footer
    assert "FACT" in card.header.text() and "Lactate rises" in card.header.text()
    assert provenance_text(full) == "turn · ledger:op_7 · turn 3 · message 118"
    # composite the popup over the panel for the screenshot (it is its own top-level window)
    base, popup = panel.grab(), card.grab()
    at = panel.mapFromGlobal(card.pos())
    img = QPixmap(max(base.width(), at.x() + popup.width()), max(base.height(), at.y() + popup.height()))
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.drawPixmap(0, 0, base)
    p.drawPixmap(at, popup)
    p.end()
    holder = QLabel()
    qtbot.addWidget(holder)
    holder.setPixmap(img)
    holder.resize(img.size())
    shot(holder, "ledger_graph_hover")


def test_mouse_hover_pops_the_card_after_a_delay(qtbot, panel: LedgerPanel) -> None:
    rect = panel.view.node_view_rect(nid(3))
    assert rect is not None
    QTest.mouseMove(panel.view.viewport(), rect.center().toPoint())
    qtbot.waitUntil(lambda: panel.card.isVisible() and panel.card.node_id == nid(3), timeout=2000)
    panel.view._set_hover("")  # pointer left every node
    qtbot.waitUntil(lambda: not panel.card.isVisible(), timeout=2000)


def test_left_click_opens_the_node_window(qtbot, panel: LedgerPanel, window_stubs, stub_core) -> None:
    rect = panel.view.node_view_rect(nid(4))
    with qtbot.waitSignal(panel.nodeOpenRequested, timeout=2000) as sig:
        QTest.mouseClick(panel.view.viewport(), Qt.MouseButton.LeftButton, pos=rect.center().toPoint())
    assert sig.args == [SID, nid(4)]
    assert len(window_stubs["window"]) == 1
    core, hub, ledger, n, parent = window_stubs["window"][0]
    assert core is stub_core and ledger is panel.ledger and n.node_id == nid(4) and parent is panel
    assert panel.selected_id == nid(4) and panel.view.items_by_id[nid(4)].selected
    assert panel.node_windows and panel.node_windows[-1].windowTitle() == n.title


def test_drag_pans_and_does_not_open(qtbot, panel: LedgerPanel, window_stubs) -> None:
    rect = panel.view.node_view_rect(nid(4))
    start = rect.center().toPoint()
    vp = panel.view.viewport()
    QTest.mousePress(vp, Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(vp, start + QPoint(40, 30))
    QTest.mouseRelease(vp, Qt.MouseButton.LeftButton, pos=start + QPoint(40, 30))
    assert window_stubs["window"] == []


def test_right_click_shows_the_node_menu(qtbot, panel: LedgerPanel, window_stubs) -> None:
    shown: list[tuple[QMenu, QPoint]] = []
    panel.exec_menu = lambda menu, pos: shown.append((menu, pos))
    rect = panel.view.node_view_rect(nid(3))
    from PySide6.QtGui import QContextMenuEvent

    local = rect.center().toPoint()
    ev = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, local, panel.view.viewport().mapToGlobal(local))
    with qtbot.waitSignal(panel.nodeMenuRequested, timeout=2000) as sig:
        panel.view.contextMenuEvent(ev)
    assert sig.args[:2] == [SID, nid(3)]
    assert len(shown) == 1 and [a.text() for a in shown[0][0].actions()] == [
        "Fork from here",
        "Ask about this",
        "Jump to turn",
        "",
        "Add note here…",
    ]
    assert window_stubs["menu"][0][3].node_id == nid(3) and window_stubs["menu"][0][4] is panel
    # right-click on empty canvas: no node menu
    ev2 = QContextMenuEvent(
        QContextMenuEvent.Reason.Mouse, QPoint(2, 2), panel.view.viewport().mapToGlobal(QPoint(2, 2))
    )
    panel.view.contextMenuEvent(ev2)
    assert len(shown) == 1


def test_zoom_controls_are_bounded(panel: LedgerPanel) -> None:
    for _ in range(30):
        panel.zoom_in.click()
    assert abs(panel.view.zoom() - lg.MAX_ZOOM) < 1e-6
    for _ in range(40):
        panel.zoom_out.click()
    assert abs(panel.view.zoom() - lg.MIN_ZOOM) < 1e-6
    panel.zoom_fit.click()
    assert lg.MIN_ZOOM <= panel.view.zoom() <= 1.0


def test_add_note_goes_under_the_selected_node(qtbot, panel: LedgerPanel, stub_core: StubCore) -> None:
    panel.select_node(nid(3))
    panel.add_note()
    dlg = panel.add_dialog
    assert not dlg.ok.isEnabled()
    dlg.title.setText("Check the power calculation")
    dlg.detail.setPlainText("n=41 may be too few")
    dlg.accept()
    qtbot.waitUntil(lambda: nid(999) in panel.view.items_by_id, timeout=3000)
    name, args, kw = next(c for c in stub_core.calls if c[0] == "add_ledger_node")
    assert args == (SID,) and kw == {
        "title": "Check the power calculation",
        "detail": "n=41 may be too few",
        "kind": "note",
        "parent_id": nid(3),
    }


def test_three_hundred_nodes_render_smoothly(qtbot, hub: EventHub, stub_core: StubCore, shot) -> None:
    stub_core.ledgers[SID] = make_ledger(random_ledger(300), 3)
    hub.set_active_session(SID)
    p = LedgerPanel(stub_core, hub)
    qtbot.addWidget(p)
    p.resize(900, 640)
    p.show()
    qtbot.waitUntil(lambda: p.ledger is not None and bool(p.view.items_by_id), timeout=3000)
    p.show_superseded.setChecked(True)
    assert len(p.view.items_by_id) == 300
    t = time.perf_counter()
    p._drawn_key = None
    p._redraw(keep_view=True)  # a full rebuild (what a live refresh costs)
    rebuild = time.perf_counter() - t
    p.view.fit_all()
    t = time.perf_counter()
    for _ in range(5):
        p.view.viewport().repaint()
    paint = (time.perf_counter() - t) / 5
    assert rebuild < 0.5, rebuild
    assert paint < 0.25, paint
    shot(p, "ledger_graph_300_fit")
    p.view.resetTransform()
    p.view.show_top()
    shot(p, "ledger_graph_300_top")
    wait_for_workspace_pools(5000)


def test_dark_scheme_screenshot(qtbot, hub: EventHub, stub_core: StubCore, shot) -> None:
    from PySide6.QtWidgets import QApplication

    from scigent.platforms.qt.app import apply_color_scheme

    theme.set_scheme_override("dark")
    apply_color_scheme(QApplication.instance(), Qt.ColorScheme.Dark)
    try:
        hub.set_active_session(SID)
        p = LedgerPanel(stub_core, hub)
        qtbot.addWidget(p)
        p.resize(760, 560)
        p.show()
        qtbot.waitUntil(lambda: p.ledger is not None and bool(p.view.items_by_id), timeout=3000)
        p.show_superseded.setChecked(True)
        shot(p, "ledger_graph_dark")
        wait_for_workspace_pools(5000)
    finally:
        theme.set_scheme_override("system")
        apply_color_scheme(QApplication.instance(), Qt.ColorScheme.Light)


def test_real_window_and_menu_builders_against_the_fake_core(qtbot, make_panel, core) -> None:
    """End to end with qt-window-core's real builders: left-click → node window, right-click → menu."""
    from PySide6.QtGui import QContextMenuEvent

    panel: LedgerPanel = make_panel(LedgerPanel, size=(760, 560))
    qtbot.waitUntil(lambda: panel.ledger is not None and bool(panel.view.items_by_id), timeout=3000)
    target = next(iter(panel.view.items_by_id))
    rect = panel.view.node_view_rect(target)
    QTest.mouseClick(panel.view.viewport(), Qt.MouseButton.LeftButton, pos=rect.center().toPoint())
    assert panel.node_windows and panel.node_windows[-1].isVisible()
    assert panel.node_windows[-1].isWindow()  # a NEW top-level window, not a child of the drawer
    shown: list[QMenu] = []
    panel.exec_menu = lambda menu, pos: shown.append(menu)
    local = rect.center().toPoint()
    panel.view.contextMenuEvent(
        QContextMenuEvent(QContextMenuEvent.Reason.Mouse, local, panel.view.viewport().mapToGlobal(local))
    )
    texts = [a.text().replace("&", "") for a in shown[0].actions() if not a.isSeparator()]
    for want in ("Fork from here", "Ask about this", "Jump to turn"):
        assert any(want in t for t in texts), texts
    for w in panel.node_windows:
        w.close()


# ------------------------------------------------------------------------------------------ fixer: scale
def _aspect(lay) -> float:
    return lay.width / max(lay.height, 1.0)


def test_many_leaves_plus_one_grandchild_still_stacks_the_leaves() -> None:
    goal = node(nid(1), None, "goal")
    leaves = [node(nid(100 + i), nid(1), "fact", t=i) for i in range(298)]
    sub = node(nid(2), nid(1), "decision")
    grand = node(nid(3), nid(2), "note")
    lay = layout_ledger((goal, *leaves, sub, grand))
    assert lay.width < 2000, lay.width  # was ~68,000 px as one row
    assert _aspect(lay) <= 4.0
    leaf_ids = {x.node_id for x in leaves}
    assert all(grid == (c in leaf_ids) for p, c, grid in lay.edges if p == nid(1))
    assert _overlaps(lay) == []
    assert lay.positions[nid(3)][1] > lay.positions[nid(2)][1] > lay.positions[nid(1)][1]


def test_three_hundred_random_nodes_stay_near_the_drawer_shape() -> None:
    lay = layout_ledger(random_ledger(300), show_superseded=True)
    assert _aspect(lay) <= 4.0, (lay.width, lay.height)
    assert _overlaps(lay) == []
    assert all((p, c) in lay.routes for p, c, _g in lay.edges)


def test_wrapped_rows_route_edges_through_the_gutter() -> None:
    goal = node(nid(1), None, "goal")
    subs = []
    for i in range(12):  # 12 small subtrees: wider than ROW_WRAP_W in one row
        subs.append(node(nid(10 + i), nid(1), "decision"))
        subs.append(node(nid(40 + i), nid(10 + i), "note"))
    lay = layout_ledger((goal, *subs))
    tops = {lay.positions[nid(10 + i)][1] for i in range(12)}
    assert len(tops) >= 2  # wrapped onto a second row
    assert lay.width <= lg.ROW_WRAP_W + BOX_W
    assert _overlaps(lay) == []


def test_fit_all_fits_three_hundred_nodes_in_the_viewport(qtbot, hub: EventHub, stub_core: StubCore) -> None:
    stub_core.ledgers[SID] = make_ledger(random_ledger(300), 3)
    hub.set_active_session(SID)
    p = LedgerPanel(stub_core, hub)
    qtbot.addWidget(p)
    p.resize(460, 640)
    p.show()
    qtbot.waitUntil(lambda: p.ledger is not None and bool(p.view.items_by_id), timeout=3000)
    p.show_superseded.setChecked(True)
    p.view.fit_all()
    rect = p.view.mapFromScene(p.view.scene().sceneRect()).boundingRect()
    vp = p.view.viewport().rect()
    assert rect.width() <= vp.width() + 2 and rect.height() <= vp.height() + 2
    wait_for_workspace_pools(5000)


def test_scheme_change_recolours_the_graph(qtbot, panel: LedgerPanel) -> None:
    from PySide6.QtWidgets import QApplication

    from scigent.platforms.qt.app import apply_color_scheme

    item = panel.view.items_by_id[nid(3)]
    assert item._dark is False
    theme.set_scheme_override("dark")
    apply_color_scheme(QApplication.instance(), Qt.ColorScheme.Dark)
    try:
        panel.refresh_theme()
        qtbot.waitUntil(lambda: panel.view.items_by_id[nid(3)]._dark is True, timeout=2000)
    finally:
        theme.set_scheme_override("system")
        apply_color_scheme(QApplication.instance(), Qt.ColorScheme.Light)
        panel.refresh_theme()


def test_add_note_here_from_the_context_menu(qtbot, panel: LedgerPanel, window_stubs, stub_core: StubCore) -> None:
    shown: list[Any] = []
    panel.exec_menu = lambda menu, pos: shown.append(menu)
    panel.show_node_menu(nid(3), QPoint(0, 0))
    action = next(a for a in shown[0].actions() if a.objectName() == "ledgerAddNoteHere")
    action.trigger()
    assert panel.selected_id == nid(3)
    dlg = panel.add_dialog
    dlg.title.setText("child note")
    dlg.accept()
    qtbot.waitUntil(lambda: any(c[0] == "add_ledger_node" for c in stub_core.calls), timeout=3000)
    _name, _args, kw = next(c for c in stub_core.calls if c[0] == "add_ledger_node")
    assert kw["parent_id"] == nid(3)
    assert panel.node_windows == []  # no window was opened to select the parent


# ------------------------------------------------------------------------------------------ fold groups
def folded_nodes() -> tuple[Any, ...]:
    """The sample ledger with the four OLDEST results under goal 2 folded into one group (minted
    last, as the store does) plus a note under one member (its subtree folds with it). The group is an
    era fold (``fold:era:``): legacy ``fold:leaf:`` tool-step groups are hidden from the graph."""
    g2, group = nid(2), nid(90)
    base = []
    for n in sample_nodes():
        if n.node_id in {nid(10 + i) for i in range(4)}:
            n = node(n.node_id, g2, "result", title=n.title, source_kind="turn", turn=n.turn_id, folded_into=group)
        base.append(n)
    under_member = node(nid(60), nid(11), "note", title="retry was slow")
    grp = node(
        group,
        g2,
        "group",
        title="4 tool steps: run_python ×4",
        detail=f"Folded under {g2}: Draft the summary for the PI\nrun_python: 4 (0 failed)",
        source_kind="fold",
        source_ref=f"fold:era:{nid(10)}",
    )
    return (*base, under_member, grp)


def test_layout_draws_only_the_folded_top_level() -> None:
    nodes = folded_nodes()
    lay = layout_ledger(nodes)
    members = {nid(10 + i) for i in range(4)} | {nid(60)}
    assert not members & set(lay.positions)  # folded steps (and what hangs under them) are not drawn
    assert nid(90) in lay.positions and lay.parent[nid(90)] == nid(2)
    assert lay.hidden == 1  # only the superseded fact counts as hidden; folded nodes are drawn as the group
    # the group sits where its first member was: before the newer, unfolded steps
    kids = [c for p, c, _g in lay.edges if p == nid(2)]
    assert kids[0] == nid(90) and set(kids[1:]) == {nid(14), nid(15)}
    # the same set as the contract's folded top level
    assert set(lay.positions) == {n.node_id for n in make_ledger(nodes).top_level()}


def test_group_node_shows_title_and_count_badge(qtbot, hub: EventHub, stub_core: StubCore, shot) -> None:
    stub_core.ledgers[SID] = make_ledger(folded_nodes())
    hub.set_active_session(SID)
    p = LedgerPanel(stub_core, hub)
    qtbot.addWidget(p)
    p.resize(760, 560)
    p.show()
    qtbot.waitUntil(lambda: nid(90) in p.view.items_by_id, timeout=3000)
    item = p.view.items_by_id[nid(90)]
    assert item.is_group and item.folded == 5 and item.badge == "(+5)" == lg.group_badge(5)
    assert item.node.title == "4 tool steps: run_python ×4"
    assert item.boundingRect().width() > BOX_W + 4.0  # the stacked card behind it
    assert not any(nid(10 + i) in p.view.items_by_id for i in range(4))
    text = p.summary.text()
    assert "5 folded into 1 group" in text and "1 superseded hidden" in text
    assert p.show_hover(nid(90))
    assert "FOLDED STEPS (+5)" in p.card.header.text() and "run_python: 4" in p.card.detail.text()
    assert "folded steps in order" in p.card.footer.text()
    shot(p, "ledger_graph_folded_group")
    wait_for_workspace_pools(5000)


def test_left_click_on_a_group_opens_its_window_and_the_menu_has_no_add_note(
    qtbot, hub: EventHub, stub_core: StubCore, window_stubs
) -> None:
    stub_core.ledgers[SID] = make_ledger(folded_nodes())
    hub.set_active_session(SID)
    p = LedgerPanel(stub_core, hub)
    qtbot.addWidget(p)
    p.resize(760, 560)
    p.show()
    qtbot.waitUntil(lambda: nid(90) in p.view.items_by_id, timeout=3000)
    p.view.centerOn(p.view.items_by_id[nid(90)])
    rect = p.view.node_view_rect(nid(90))
    with qtbot.waitSignal(p.nodeOpenRequested, timeout=2000) as sig:
        QTest.mouseClick(p.view.viewport(), Qt.MouseButton.LeftButton, pos=rect.center().toPoint())
    assert sig.args == [SID, nid(90)] and window_stubs["window"][-1][3].node_id == nid(90)
    shown: list[Any] = []
    p.exec_menu = lambda menu, pos: shown.append(menu)
    p.show_node_menu(nid(90), QPoint(5, 5))
    assert [a.text() for a in shown[0].actions()] == ["Fork from here", "Ask about this", "Jump to turn"]
    # "Add note" with a group selected files the note beside the steps (under the group's parent)
    p.select_node(nid(90))
    p.add_note()
    p.add_dialog.title.setText("Note beside the folded steps")
    p.add_dialog.accept()
    qtbot.waitUntil(lambda: any(c[0] == "add_ledger_node" for c in stub_core.calls), timeout=3000)
    kw = next(c[2] for c in stub_core.calls if c[0] == "add_ledger_node")
    assert kw["parent_id"] == nid(2)
    wait_for_workspace_pools(5000)


# ------------------------------------------------------------------------------------------ ledger v2 units
def _units_panel(qtbot, hub: EventHub, stub_core: StubCore) -> LedgerPanel:
    from qt.workspace.ledger_v2_support import SID as USID
    from qt.workspace.ledger_v2_support import units_nodes, v2_ledger

    stub_core.ledgers[USID] = v2_ledger(units_nodes())
    hub.set_active_session(USID)
    p = LedgerPanel(stub_core, hub)
    qtbot.addWidget(p)
    p.resize(760, 560)
    p.show()
    qtbot.waitUntil(lambda: p.ledger is not None and bool(p.view.items_by_id), timeout=3000)
    return p


def test_graph_shows_only_visible_nodes_and_a_closed_unit_collapsed(qtbot, hub: EventHub, stub_core, shot) -> None:
    from qt.workspace.ledger_v2_support import C2, K4, Q1, QS, TOOL, UNIT, UP, V3

    p = _units_panel(qtbot, hub, stub_core)
    # the closed unit is ONE top-level card; its contract subtree, verdicts and the tool node are hidden
    assert set(p.visible_node_ids()) == {UNIT, C2, V3, K4, UP, Q1, QS}
    assert TOOL not in p.view.items_by_id
    unit = p.view.items_by_id[UNIT]
    assert unit.is_unit and unit.stacked and not unit.is_group and unit.badge == ""
    assert unit.boundingRect().width() > BOX_W + 4.0  # the stack card behind it
    assert lg.kind_label(unit.node) == "CONTRACT · closed" and lg.kind_label(p.nodes_by_id[C2]) == "CONTRACT"
    text = p.summary.text()
    # graph-visible stored nodes (a unit's members count, as a group's do; verdicts and the tool node
    # do not): 8 in the closed unit + 6 outside; the resolved contract and superseded v1 are not active
    assert text.startswith("14 nodes · 12 active") and "1 closed unit" in text and "group" not in text
    shot(p, "ledger_graph_units")
    wait_for_workspace_pools(5000)


def test_verdict_dot_sits_on_criterion_contract_and_unit_nodes(qtbot, hub: EventHub, stub_core) -> None:
    from qt.workspace.ledger_v2_support import C2, K4, QS, UNIT, UP

    p = _units_panel(qtbot, hub, stub_core)
    items = p.view.items_by_id
    assert items[UNIT].verdict_color() == theme.ledger_verdict_dot_color("unmet", dark=items[UNIT].dark)
    assert items[K4].verdict_color() == theme.ledger_verdict_dot_color(None, dark=items[K4].dark)  # pending
    assert items[C2].has_verdict_dot and not items[UP].has_verdict_dot and items[QS].verdict_color() is None
    dot = items[K4].verdict_dot_rect()
    assert dot.width() == lg.VERDICT_DOT and dot.right() == BOX_W - items[K4].PAD  # right-aligned
    # it paints: the dot's pixel carries the verdict colour
    item = items[UNIT]
    pix = QPixmap(int(BOX_W) + 20, int(BOX_H) + 20)
    pix.fill(QColor(theme.palette(item.dark).window_base))
    painter = QPainter(pix)
    painter.translate(6, 6)
    item.paint_content(painter, item.frame_rect())
    painter.end()
    c = dot.center()
    got = pix.toImage().pixelColor(int(c.x()) + 6, int(c.y()) + 6)
    want = theme.ledger_verdict_dot_color("unmet", dark=item.dark)
    assert abs(got.red() - want.red()) < 40 and abs(got.green() - want.green()) < 40
    assert "unmet" in p.view.accessible_text(UNIT) and "Closed contract" in p.view.accessible_text(UNIT)
    wait_for_workspace_pools(5000)


def test_unit_hover_card_lists_the_tally_and_the_contract_line(qtbot, hub: EventHub, stub_core) -> None:
    from qt.workspace.ledger_v2_support import UNIT

    p = _units_panel(qtbot, hub, stub_core)
    assert p.show_hover(UNIT)
    assert "CONTRACT · closed" in p.card.header.text()
    detail = p.card.detail.text()
    assert "1 met · 1 unmet · 1 open" in detail and "Use logistic growth." not in detail
    assert detail.splitlines()[0] == "1 met · 1 unmet · 1 open"
    assert "closed contract" in p.card.footer.text()
    assert lg.unit_tally_text((0, 0, 0, 0)) == "No criteria"
    assert lg.unit_tally_text((2, 1, 0, 1)) == "2 met · 1 unmet · 1 open"
    wait_for_workspace_pools(5000)


def test_superseded_nodes_are_muted_and_struck_out_never_dashed(qtbot, hub: EventHub, stub_core) -> None:
    p = _units_panel(qtbot, hub, stub_core)
    assert not hasattr(lg.LedgerNodeItem, "frame_dashed")
    sup = lg.LedgerNodeItem(node(nid(6), None, "fact", "superseded"), dark=False)
    assert sup.colors() == theme.ledger_node_colors("fact", "superseded", dark=False)
    assert p.view.items_by_id  # drawn without a dashed hook on any item
    wait_for_workspace_pools(5000)


def test_left_click_on_a_unit_opens_its_window_and_the_menu_has_no_add_note(
    qtbot, hub: EventHub, stub_core, window_stubs
) -> None:
    from qt.workspace.ledger_v2_support import SID as USID
    from qt.workspace.ledger_v2_support import UNIT

    p = _units_panel(qtbot, hub, stub_core)
    with qtbot.waitSignal(p.nodeOpenRequested, timeout=2000) as sig:
        p.view.nodeClicked.emit(UNIT)
    assert sig.args == [USID, UNIT] and window_stubs["window"][-1][3].node_id == UNIT
    shown: list[Any] = []
    p.exec_menu = lambda menu, pos: shown.append(menu)
    p.show_node_menu(UNIT, QPoint(5, 5))
    assert "Add note here…" not in [a.text() for a in shown[0].actions()]
    wait_for_workspace_pools(5000)
