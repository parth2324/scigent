"""The rendering interface (naive implementations must already work) and the panel registry."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QSize, Qt, QUrl
from PySide6.QtWidgets import QLabel

from scigent.platforms.qt import panels, rendering
from scigent.platforms.qt.fake_core import ASSETS_DIR, REPLY_MARKDOWN


def test_markdown_document_renders_gfm_table_code_and_tasks(qapp) -> None:
    doc = rendering.markdown_to_document(REPLY_MARKDOWN, base_url=QUrl.fromLocalFile(str(ASSETS_DIR) + "/"))
    text = doc.toPlainText()
    assert "Lactate rises" in text and "def logistic" in text
    tables = [f for f in doc.rootFrame().childFrames() if f.__class__.__name__ == "QTextTable"]
    assert tables and tables[0].rows() == 4 and tables[0].columns() == 4
    same = rendering.markdown_to_document("# again", document=doc)
    assert same is doc and doc.toPlainText().strip() == "again"


def test_highlight_code_emits_inline_styles(qapp) -> None:
    html_light = rendering.highlight_code("def f(x):\n    return x  # c\n", "python", dark=False)
    html_dark = rendering.highlight_code("def f(x):\n    return x\n", "python", dark=True)
    assert "<pre" in html_light and "style=" in html_light and html_light != html_dark
    assert "<pre" in rendering.highlight_code("no idea what this is", "not-a-language")


def test_svg_pdf_and_image_decoding(qapp) -> None:
    svg = (ASSETS_DIR / "pathway.svg").read_bytes()
    img = rendering.render_svg(svg)
    assert not img.isNull() and img.size() == QSize(360, 200)
    assert rendering.render_svg(svg, QSize(180, 100)).size() == QSize(180, 100)
    assert rendering.render_svg(b"not svg").isNull()

    pdf = ASSETS_DIR / "report_brief.pdf"
    assert rendering.pdf_page_count(pdf) == 2
    page = rendering.render_pdf_page(pdf, 1, scale=1.0)
    assert not page.isNull() and page.width() == 612 and page.height() == 792
    assert page.pixelColor(10, 10).lightness() > 200  # white paper
    assert not rendering.render_pdf_page(pdf.read_bytes(), 0, scale=0.5).isNull()
    with pytest.raises(IndexError):
        rendering.render_pdf_page(pdf, 5)

    png = rendering.image_from_bytes((ASSETS_DIR / "growth_curve.png").read_bytes())
    assert png.size() == QSize(320, 200)
    assert not rendering.image_from_bytes(svg).isNull()
    assert not rendering.image_from_bytes(svg, "image/svg+xml").isNull()
    assert rendering.image_from_bytes(b"garbage").isNull()


@pytest.fixture
def clean_registry():
    saved = dict(panels._REGISTRY)
    panels._reset_for_tests()
    yield
    panels._reset_for_tests()
    panels._REGISTRY.update(saved)


def test_panel_registry(clean_registry, qapp, fake_core, hub) -> None:
    def factory(core, h):
        return QLabel("x")

    b = panels.register_panel(panels.PanelSpec("files", "Files", factory, order=20))
    a = panels.register_panel(panels.PanelSpec("notes", "Notes", factory, order=10))
    d = panels.register_panel(
        panels.PanelSpec(
            "subagents", "Subagents", factory, group="delegation", area=Qt.DockWidgetArea.LeftDockWidgetArea
        )
    )
    assert panels.panels() == [d, a, b]
    assert panels.get_panel("files") is b and b.object_name == "dock.files"
    with pytest.raises(ValueError):
        panels.register_panel(panels.PanelSpec("files", "Dup", factory))
    panels.register_panel(panels.PanelSpec("files", "Files 2", factory), replace=True)
    with pytest.raises(ValueError):
        panels.register_panel(panels.PanelSpec("bad.id", "x", factory))
    widget = panels.get_panel("notes").factory(fake_core, hub)
    assert isinstance(widget, QLabel)
    widget.deleteLater()
    panels.unregister_panel("notes")
    assert panels.get_panel("notes") is None


def test_load_builtin_panels_tolerates_missing_modules(clean_registry) -> None:
    assert panels.load_builtin_panels(("scigent.platforms.qt.workspace.no_such_panels_module",)) == []
    with pytest.raises(ModuleNotFoundError):
        panels.load_builtin_panels(("scigent.platforms.qt.no_such_package.panels",))


# ------------------------------------------------------------------ chrome migration (UI_PHASE_B WS1)
def test_owned_toolbars_use_variants_and_glyphs_not_text_glyphs(qtbot) -> None:
    from PySide6.QtWidgets import QPlainTextEdit, QWidget

    from scigent.platforms.qt.chat.toasts import Toast
    from scigent.platforms.qt.workspace.code_view import FindBar
    from scigent.platforms.qt.workspace.image_view import ImageView
    from scigent.platforms.qt.workspace.pdf_view import PdfView

    host = QWidget()
    qtbot.addWidget(host)
    toast = Toast("Done", "child finished", "info", host)
    assert toast.close_button.property("variant") == "icon" and not toast.close_button.icon().isNull()
    assert toast.close_button.text() == ""  # no "×" text glyph
    edit = QPlainTextEdit()
    qtbot.addWidget(edit)
    bar = FindBar(edit)
    qtbot.addWidget(bar)
    for b in (bar.prev_btn, bar.next_btn, bar.close_btn):
        assert b.property("variant") == "icon" and not b.icon().isNull() and b.text() == ""
    pdf = PdfView()
    qtbot.addWidget(pdf)
    assert pdf.prev_btn.property("variant") == "icon" and pdf.prev_btn.text() == ""
    assert pdf.open_btn.property("variant") == "flat"
    image = ImageView()
    qtbot.addWidget(image)
    assert image.fit_btn.property("variant") == "flat" and image.zoom_in_btn.property("variant") == "icon"


def test_transcript_painter_reads_radii_from_shape() -> None:
    from scigent.platforms.qt.chat import render

    assert not hasattr(render, "BUBBLE_RADIUS")  # the bubble radius is SHAPE.radius_bubble now
