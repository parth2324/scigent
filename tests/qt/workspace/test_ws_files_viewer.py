"""Files panel (tree, changed list, filter) and the viewer (code, markdown, CSV, image, SVG, PDF).

Files open as tabs of the chat pane (``shell/center_tabs``, item kind ``file``); :class:`Viewer` wires
those tabs to ``hub.openFileRequested`` the way the main window does.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSize
from PySide6.QtWidgets import QLabel

from scigent.platforms.qt.contracts import FileEntry
from scigent.platforms.qt.shell.center_tabs import CenterTabs
from scigent.platforms.qt.workspace.code_view import CodeView
from scigent.platforms.qt.workspace.files import FilesPanel, diff_snapshot
from scigent.platforms.qt.workspace.image_view import ImageView
from scigent.platforms.qt.workspace.pdf_view import PdfView
from scigent.platforms.qt.workspace.viewer import FileView, file_key


class Viewer(CenterTabs):
    """The chat pane's tabs with a stand-in chat, opening files like the main window."""

    def __init__(self, core, hub) -> None:
        import scigent.platforms.qt.workspace.panels as wpanels

        wpanels.register()
        super().__init__(QLabel("chat"), core, hub)
        hub.openFileRequested.connect(self.open_file)

    def open_file(self, session_id: str, path: str) -> FileView | None:
        return self.open(self.hub.active_session_id, "file", file_key(self.hub.active_session_id, session_id, path))

    def count(self) -> int:
        return len(self.entries())


def _top_names(panel: FilesPanel) -> list[str]:
    return [panel.tree.topLevelItem(i).text(0) for i in range(panel.tree.topLevelItemCount())]


def test_files_tree_lazy_loads_and_opens_files(qtbot, make_panel, recorder, shot) -> None:
    panel: FilesPanel = make_panel(FilesPanel, size=(420, 520))
    qtbot.waitUntil(lambda: panel.loaded_once and panel.tree.topLevelItemCount() == 4, timeout=3000)
    assert _top_names(panel) == ["analysis", "figures", "reports", "README.md"]  # dirs first
    analysis = panel.tree.topLevelItem(0)
    analysis.setExpanded(True)
    qtbot.waitUntil(lambda: analysis.childCount() == 2 and analysis.child(0).text(0) == "fit_model.py", timeout=3000)
    assert analysis.child(1).text(0) == "results.csv" and analysis.child(1).text(1) != ""
    shot(panel, "ws_files_tree")

    panel.tree.itemActivated.emit(analysis.child(0), 0)
    assert recorder.named("openFileRequested")[-1] == ("sess_lactate", "analysis/fit_model.py")


def test_files_toolbar_is_borderless_icon_buttons(qtbot, make_panel) -> None:
    from PySide6.QtCore import Qt

    from scigent.platforms.qt.rendering.theme import SHAPE

    panel: FilesPanel = make_panel(FilesPanel, size=(420, 520))
    side = SHAPE.icon_button
    for b, name in ((panel.tree_btn, "Tree"), (panel.changed_btn, "Changed"), (panel.refresh_btn, "Refresh")):
        assert b.property("variant") == "icon" and b.accessibleName() == name and name in b.toolTip()
        assert not b.icon().isNull() and b.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonIconOnly
        assert b.size() == QSize(side, side)
    glyph = {b: str(b.property("scigentGlyph")).split("|")[0] for b in (panel.tree_btn, panel.changed_btn)}
    assert glyph == {panel.tree_btn: "tree", panel.changed_btn: "view_list"}  # Tree is not the graph glyph
    assert panel.tree_btn.isChecked() and panel.mode() == "tree"
    panel.changed_btn.click()
    assert panel.mode() == "changed" and not panel.tree_btn.isChecked()  # still one exclusive group
    panel.tree_btn.click()
    assert panel.mode() == "tree"


def test_files_reload_keeps_expansion_and_marks_changes(qtbot, make_panel, core, hub, shot) -> None:
    panel: FilesPanel = make_panel(FilesPanel, size=(420, 520))
    qtbot.waitUntil(lambda: panel.loaded_once and len(panel.changed_rows()) == 6, timeout=3000)
    assert all(r.status is None for r in panel.changed_rows())
    reports = panel.tree.topLevelItem(2)
    reports.setExpanded(True)
    qtbot.waitUntil(lambda: reports.childCount() == 1 and reports.child(0).text(0) != "…", timeout=3000)

    # the agent writes a new file into the workspace (an ordinary file: there is no report pipeline)
    with core.inner._lock:  # noqa: SLF001 - the fake's virtual workspace
        core.inner._files["sess_lactate"]["reports/report_full.pdf"] = "report_brief.pdf"  # noqa: SLF001
    hub.workspaceChanged.emit("sess_lactate", "files")
    qtbot.waitUntil(lambda: any(r.status == "A" for r in panel.changed_rows()), timeout=5000)
    added = [r.entry.path for r in panel.changed_rows() if r.status == "A"]
    assert added == ["reports/report_full.pdf"]
    qtbot.waitUntil(lambda: "reports" in panel.expanded_paths(), timeout=3000)
    reports = panel.tree.topLevelItem(2)
    qtbot.waitUntil(lambda: reports.childCount() == 2, timeout=3000)

    panel.set_mode("changed")
    panel.changed_only.setChecked(True)
    assert panel.flat.topLevelItemCount() == 1
    row = panel.flat.topLevelItem(0)
    assert (row.text(0), row.text(1)) == ("A", "reports/report_full.pdf")
    panel.changed_only.setChecked(False)
    assert panel.flat.topLevelItemCount() == 7
    shot(panel, "ws_files_changed")


def test_files_filter_uses_search(qtbot, make_panel, hub) -> None:
    panel: FilesPanel = make_panel(FilesPanel)
    qtbot.waitUntil(lambda: panel.loaded_once, timeout=3000)
    panel.filter.setText("svg")
    qtbot.waitUntil(lambda: panel.flat.topLevelItemCount() == 1, timeout=3000)
    assert panel.flat.topLevelItem(0).text(1) == "figures/pathway.svg"
    assert panel.stack.currentWidget() is panel._flat_page
    panel.filter.clear()
    qtbot.waitUntil(lambda: panel.stack.currentWidget() is panel.tree, timeout=3000)
    hub.set_active_session("sess_blank")
    qtbot.waitUntil(lambda: "empty" in panel.empty.text(), timeout=3000)


def test_diff_snapshot_statuses() -> None:
    base = {"a.txt": (1, 1.0), "b.txt": (2, 2.0), "gone.txt": (3, 3.0)}
    files = [FileEntry("a.txt", "a.txt", "text", 1, 1.0), FileEntry("b.txt", "b.txt", "text", 5, 9.0)]
    files.append(FileEntry("new.txt", "new.txt", "text", 1, 10.0))
    rows, snap = diff_snapshot(base, files)
    assert [(r.entry.path, r.status) for r in rows] == [
        ("new.txt", "A"),
        ("b.txt", "M"),
        ("a.txt", None),
        ("gone.txt", "D"),
    ]
    assert set(snap) == {"a.txt", "b.txt", "new.txt"}


# --------------------------------------------------------------------------------------------- viewer
def _open(qtbot, viewer: Viewer, path: str) -> FileView:
    view = viewer.open_file("sess_lactate", path)
    assert view is not None
    qtbot.waitUntil(lambda: view.content is not None, timeout=3000)
    return view


def test_viewer_code_highlight_line_numbers_find_goto(qtbot, make_panel, shot) -> None:
    viewer: Viewer = make_panel(Viewer, size=(760, 520))
    assert viewer.current_widget() is viewer.chat and not viewer.bar_visible()
    view = _open(qtbot, viewer, "analysis/fit_model.py")
    code: CodeView = view.code_view()
    qtbot.waitUntil(lambda: code.is_highlighted, timeout=5000)
    assert code.language() == "python"
    assert code.line_count() == len(code.text().rstrip("\n").splitlines())
    assert code.editor.document().toPlainText().strip() == code.text().strip()
    # Pygments colours made it into the document.
    colours = set()
    block = code.editor.document().begin()
    while block.isValid():
        for r in block.layout().formats():
            colours.add(r.format.foreground().color().name())
        it = block.begin()
        while not it.atEnd():
            colours.add(it.fragment().charFormat().foreground().color().name())
            it += 1
        block = block.next()
    assert len(colours) >= 3
    assert code.editor.isReadOnly() and code.editor.line_number_width() > 0

    code.find_bar.open_bar()
    code.find_bar.field.setText("def ")
    assert code.find_bar.match_count() == 2
    assert code.find_bar.count.text() == "1 of 2"
    code.find_bar.find_next()
    assert code.find_bar.count.text() == "2 of 2"
    code.find_bar.find_next()  # wraps
    assert code.find_bar.count.text() == "1 of 2"
    code.goto_line(5)
    assert code.current_line() == 5
    shot(viewer, "ws_viewer_code")
    code.find_bar.close_bar()
    assert code.editor.extraSelections() == []

    # Re-opening the same file focuses the existing tab.
    assert viewer.open_file("sess_lactate", "analysis/fit_model.py") is view
    assert viewer.count() == 1


def test_viewer_markdown_csv_image_svg(qtbot, make_panel, shot) -> None:
    viewer: Viewer = make_panel(Viewer, size=(760, 520))
    md = _open(qtbot, viewer, "README.md")
    assert md.mode == "rendered"
    assert "Hypoxia lactate study" in md.view("rendered").document().toPlainText()
    md.set_mode("source")
    assert viewer.current_widget().stack.currentWidget() is md.code_view()
    md.set_mode("rendered")
    shot(viewer, "ws_viewer_markdown")

    csv_view = _open(qtbot, viewer, "analysis/results.csv")
    assert csv_view.mode == "table"
    qtbot.waitUntil(lambda: csv_view.table() is not None and csv_view.table().rowCount() == 3, timeout=3000)
    table = csv_view.table()
    assert table.columnCount() == 4 and table.horizontalHeaderItem(2).text() == "lactate_mM"
    assert table.item(1, 2).text() == "4.0"
    shot(viewer, "ws_viewer_csv")

    png = _open(qtbot, viewer, "figures/growth_curve.png")
    image: ImageView = png.view("image")
    qtbot.waitUntil(lambda: not image.image().isNull(), timeout=3000)
    assert image.image().size() == QSize(320, 200)
    image.set_zoom(2.0)
    assert image.displayed_size() == QSize(640, 400)
    image.zoom_out()
    assert image.zoom == 1.5
    image.set_fit(True)
    assert image.fit and image.zoom <= 1.0
    shot(viewer, "ws_viewer_png")

    svg = _open(qtbot, viewer, "figures/pathway.svg")
    sview: ImageView = svg.view("image")
    qtbot.waitUntil(lambda: not sview.image().isNull(), timeout=3000)
    with qtbot.waitSignal(sview.rendered, timeout=3000):
        sview.set_zoom(2.0)
    assert "SVG" in sview.info_label.text()
    shot(viewer, "ws_viewer_svg")
    assert viewer.count() == 4


def test_viewer_pdf_and_errors_and_session_switch(qtbot, make_panel, hub, shot) -> None:
    viewer: Viewer = make_panel(Viewer, size=(760, 620))
    pdf_tab = _open(qtbot, viewer, "reports/report_brief.pdf")
    pdf: PdfView = pdf_tab.view("pdf")
    qtbot.waitUntil(lambda: pdf.page_count() == 2, timeout=5000)
    qtbot.waitUntil(lambda: 0 in pdf.rendered_pages(), timeout=5000)
    shot(viewer, "ws_viewer_pdf")

    missing = viewer.open_file("sess_lactate", "nope/missing.txt")
    qtbot.waitUntil(lambda: "Could not open" in missing.state.text(), timeout=3000)
    assert "No such file" in missing.state.text()

    hub.set_active_session("sess_fanout")  # each session has its own tab set
    assert viewer.count() == 0 and viewer.current_widget() is viewer.chat and not viewer.bar_visible()
    hub.set_active_session("sess_lactate")
    assert viewer.count() == 2 and viewer.current_widget() is missing


def test_viewer_reloads_open_tabs_on_files_changed(qtbot, make_panel, core, hub) -> None:
    viewer: Viewer = make_panel(Viewer)
    _open(qtbot, viewer, "analysis/fit_model.py")
    before = sum(1 for n, _ in core.calls if n == "read_file")
    hub.workspaceChanged.emit("sess_lactate", "files")
    qtbot.waitUntil(lambda: sum(1 for n, _ in core.calls if n == "read_file") == before + 1, timeout=3000)


def test_pdf_view_zoom_navigation_and_save(qtbot, tmp_path: Path) -> None:
    from scigent.platforms.qt.fake_core import ASSETS_DIR

    view = PdfView()
    qtbot.addWidget(view)
    view.resize(700, 500)
    view.show()
    data = (ASSETS_DIR / "report_brief.pdf").read_bytes()
    with qtbot.waitSignal(view.loaded, timeout=5000):
        view.load_bytes(data, name="report.pdf")
    assert view.page_total.text() == "/ 2"
    view.set_zoom(1.0)
    assert view.zoom == 1.0
    qtbot.waitUntil(lambda: 0 in view.rendered_pages(), timeout=5000)
    page0 = view._pages[0]
    assert page0.width() == round(612 * 96 / 72)
    view.zoom_in()
    assert view.zoom == 1.25
    view.go_to_page(1)
    qtbot.waitUntil(lambda: view.page_spin.value() == 2, timeout=3000)
    qtbot.waitUntil(lambda: 1 in view.rendered_pages(), timeout=5000)
    view.set_zoom("fit-width")
    assert view.zoom < 1.25

    target = tmp_path / "copy.pdf"
    saved: list[Path] = []
    view.save_to(target, on_done=saved.append)
    qtbot.waitUntil(lambda: bool(saved), timeout=3000)
    assert target.read_bytes() == data

    with qtbot.waitSignal(view.failed, timeout=5000):
        view.load_bytes(b"not a pdf")
    assert "could not be opened" in view.message.text()


def test_code_view_counts_source_lines_not_the_final_newline(qtbot) -> None:
    view = CodeView()
    qtbot.addWidget(view)
    with qtbot.waitSignal(view.highlighted, timeout=5000):
        view.set_code("a = 1\nb = 2\n", "python")
    assert view.line_count() == 2
    with qtbot.waitSignal(view.highlighted, timeout=5000):
        view.set_code("x = 1\n\n", "python")  # a real blank last line is kept
    assert view.line_count() == 2


def test_restored_missing_file_tab_is_dropped_silently(qtbot, core, hub) -> None:
    hub.set_active_session("sess_lactate")
    viewer = Viewer(core, hub)
    qtbot.addWidget(viewer)
    restored = {
        "sessions": {
            "sess_lactate": {
                "tabs": [["file", "README.md", "README.md"], ["file", "gone/old.txt", "old.txt"]],
                "current": ["file", "gone/old.txt"],
            }
        },
        "order": ["sess_lactate"],
    }
    assert viewer.restore(restored) == 2
    # lazily: the current (missing) one is built, then dropped; README's tab is only a title so far
    qtbot.waitUntil(lambda: [e.key for e in viewer.entries()] == ["README.md"], timeout=3000)
    assert viewer.current() == ("file", "README.md")
    view = viewer.current_widget()
    assert isinstance(view, FileView)
    qtbot.waitUntil(lambda: view.content is not None, timeout=3000)


def test_viewer_zoom_buttons_are_a_matched_glyph_pair(qtbot) -> None:
    """Zoom out is the "minus" glyph beside Zoom in's "plus" (not a text "−" of another weight and colour)."""
    for cls in (ImageView, PdfView):
        view = cls()
        qtbot.addWidget(view)
        pair = (view.zoom_out_btn, view.zoom_in_btn)
        assert [str(b.property("scigentGlyph")).split("|")[:2] for b in pair] == [["minus", "muted"], ["plus", "muted"]]
        assert all(not b.icon().isNull() and b.property("variant") == "icon" for b in pair), cls
        assert view.zoom_out_btn.accessibleName() == "Zoom out"
