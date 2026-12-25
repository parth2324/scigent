"""Registry + the read-mostly research panels: ledger (graph smoke test), artifacts gallery."""

from __future__ import annotations

from PySide6.QtWidgets import QWidget

from scigent.platforms.qt import panels
from scigent.platforms.qt.workspace import panels as ws_panels
from scigent.platforms.qt.workspace.artifacts import ArtifactsPanel
from scigent.platforms.qt.workspace.ledger import LedgerPanel

EXPECTED_IDS = ("files", "artifacts", "ledger")


def test_workspace_panels_register_with_stable_ids(qtbot, core, hub) -> None:
    saved = dict(panels._REGISTRY)
    try:
        panels._reset_for_tests()
        specs = ws_panels.register()
        ws_panels.register()  # idempotent
        assert tuple(s.id for s in specs) == EXPECTED_IDS
        registered = {s.id: s for s in panels.panels()}
        assert set(registered) == set(EXPECTED_IDS)
        assert registered["ledger"].object_name == "dock.ledger"
        assert not {"memo", "brief", "reports"} & set(registered)  # ledger-only
        assert all(s.group == "workspace" for s in specs)
        # what they open is a chat-pane tab, by item kind (no "viewer" panel any more)
        assert "viewer" not in registered
        for kind in ("file", "ledger_node"):
            spec = panels.item_kind(kind)
            assert spec is not None and spec.glyph and spec.label
        assert panels.item_kind("file").title("analysis/fit_model.py") == "fit_model.py"
        hub.set_active_session("sess_lactate")
        for spec in specs:  # every factory builds a widget against the core
            widget = spec.factory(core, hub)
            qtbot.addWidget(widget)
            assert isinstance(widget, QWidget)
    finally:
        panels._reset_for_tests()
        panels._REGISTRY.update(saved)
    # The module import path used by the shell registers them too.
    assert panels.load_builtin_panels(("scigent.platforms.qt.workspace.panels",))


def test_ledger_graph_against_the_fake_core(qtbot, make_panel, core, shot) -> None:
    """The graph panel's own behaviour is in ``test_ws_ledger_graph``; here: it loads a real core's ledger."""
    panel: LedgerPanel = make_panel(LedgerPanel, size=(640, 480))
    qtbot.waitUntil(lambda: panel.ledger is not None and bool(panel.view.items_by_id), timeout=3000)
    # the folded, graph-visible top level is drawn; ledger v2 hides the legacy tool steps and their
    # tool-step fold group (delegations and tool calls live in the Subagents tab)
    visible = set(panel.visible_node_ids())
    assert visible == {n.node_id for n in panel.ledger.top_level()}
    hidden = {n.node_id for n in panel.ledger.nodes if not panel.ledger.graph_visible(n)}
    assert any(n.kind == "group" and n.node_id in hidden for n in panel.ledger.nodes)
    assert not hidden & visible
    assert any(n.kind == "goal" for n in panel.ledger.nodes)
    shot(panel, "ws_ledger")


def test_artifacts_gallery_thumbnails_filter_and_open(qtbot, make_panel, core, recorder, shot) -> None:
    panel: ArtifactsPanel = make_panel(ArtifactsPanel, size=(640, 420))
    qtbot.waitUntil(lambda: panel.grid.count() == 3, timeout=3000)
    qtbot.waitUntil(
        lambda: panel.has_thumbnail("figures/growth_curve.png") and panel.has_thumbnail("figures/pathway.svg"),
        timeout=5000,
    )
    labels = [panel.grid.item(i).text().splitlines()[0] for i in range(3)]
    assert labels == ["Lactate table", "Pathway sketch", "Growth curves"]  # newest first
    assert panel.grid.item(2).text() == "Growth curves"  # ledger artifacts carry no caption
    # no separate count label: each category entry carries its own live count
    assert not hasattr(panel, "count_label")
    entries = [panel.kind_combo.itemText(i) for i in range(panel.kind_combo.count())]
    assert entries == ["All (3)", "Figures (2)", "Tables & text (1)", "Documents (0)"]
    shot(panel, "ws_artifacts")

    panel.kind_combo.setCurrentIndex(1)  # Figures
    assert [panel.grid.item(i).isHidden() for i in range(3)] == [True, False, False]
    assert panel.kind_combo.currentText() == "Figures (2)"
    panel.kind_combo.setCurrentIndex(0)
    panel.filter.setText("pathway")
    assert [panel.grid.item(i).isHidden() for i in range(3)] == [True, False, True]
    # the counts follow the text filter live: each entry says what choosing it would show
    assert panel.kind_combo.currentText() == "All (1)" and panel.kind_combo.itemText(1) == "Figures (1)"
    panel.filter.setText("")
    assert panel.kind_combo.currentText() == "All (3)"

    pathway = next(n for n in core.inner.get_ledger("sess_lactate").nodes if n.title == "Pathway sketch")
    panel.open_artifact(pathway.node_id)  # an artifact's ref is its ledger node id
    assert recorder.named("openFileRequested")[-1] == ("sess_lactate", "figures/pathway.svg")


def test_artifacts_follow_session_and_workspace_changes(qtbot, make_panel, core, hub) -> None:
    panel: ArtifactsPanel = make_panel(ArtifactsPanel)
    qtbot.waitUntil(lambda: panel.grid.count() == 3, timeout=3000)
    hub.set_active_session("sess_blank")
    qtbot.waitUntil(lambda: "No artifacts yet" in panel.empty.text(), timeout=3000)
    assert panel.grid.count() == 0
    assert panel.kind_combo.itemText(0) == "All"  # nothing loaded: bare labels, no stale counts
    hub.set_active_session("sess_lactate")
    qtbot.waitUntil(lambda: panel.grid.count() == 3, timeout=3000)
    n = sum(1 for name, _ in core.calls if name == "list_artifacts")
    hub.workspaceChanged.emit("sess_lactate", "artifacts")
    qtbot.waitUntil(lambda: sum(1 for name, _ in core.calls if name == "list_artifacts") == n + 1, timeout=3000)


def test_artifact_category_combo_shows_its_whole_count(qtbot, make_panel, core) -> None:
    """The closed combo draws "Tables & text (1)" whole, and widens when a count gains a digit (the
    default AdjustToContentsOnFirstShow froze the width at the bare labels and clipped the "(n)")."""
    from PySide6.QtWidgets import QApplication, QComboBox

    from scigent.platforms.qt.rendering import theme

    app = QApplication.instance()
    before = app.styleSheet()
    theme.apply_app_stylesheet(app, False)
    try:
        panel: ArtifactsPanel = make_panel(ArtifactsPanel, size=(640, 420))
        combo = panel.kind_combo
        assert combo.sizeAdjustPolicy() == QComboBox.SizeAdjustPolicy.AdjustToContents
        qtbot.waitUntil(lambda: panel.grid.count() == 3, timeout=3000)
        combo.setCurrentIndex(2)
        assert combo.currentText() == "Tables & text (1)"

        def fits() -> bool:
            text_w = combo.fontMetrics().horizontalAdvance(combo.currentText())
            return combo.width() >= combo.sizeHint().width() and combo.sizeHint().width() >= text_w + 16

        qtbot.waitUntil(fits, timeout=2000)
        narrow = combo.sizeHint().width()
        text_art = next(a for a in panel.artifacts() if a.kind in {"text", "code", "markdown"})
        panel._update_counts([text_art] * 12)  # "Tables & text (12)": one more digit
        assert combo.currentText() == "Tables & text (12)"
        assert combo.sizeHint().width() > narrow
        qtbot.waitUntil(fits, timeout=2000)
    finally:
        app.setStyleSheet(before)


def test_artifact_counts_stay_bare_for_a_session_without_artifacts(qtbot, make_panel, core, hub) -> None:
    """An empty session keeps the bare category labels: typing in the filter (and clearing it) does
    not bring in "All (0)" / "Figures (0)" that the reload never showed."""
    panel: ArtifactsPanel = make_panel(ArtifactsPanel, session="sess_blank")
    qtbot.waitUntil(lambda: "No artifacts yet" in panel.empty.text(), timeout=3000)
    bare = ["All", "Figures", "Tables & text", "Documents"]

    def entries() -> list[str]:
        return [panel.kind_combo.itemText(i) for i in range(panel.kind_combo.count())]

    assert entries() == bare
    panel.filter.setText("anything")
    assert entries() == bare
    panel.filter.setText("")
    panel.kind_combo.setCurrentIndex(1)
    assert entries() == bare
