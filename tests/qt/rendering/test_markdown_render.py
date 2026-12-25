"""Markdown → QTextDocument: structure ("golden-ish"), theming, link/HTML policy, images, timing."""

from __future__ import annotations

import statistics
import threading
import time

import pytest
from PySide6.QtCore import QUrl
from PySide6.QtGui import QImage, QTextCharFormat, QTextDocument, QTextFormat
from PySide6.QtWidgets import QTextBrowser

from scigent.platforms.qt import rendering
from scigent.platforms.qt.fake_core import ASSETS_DIR, REPLY_MARKDOWN
from scigent.platforms.qt.rendering import markdown as md_mod

BASE = QUrl.fromLocalFile(str(ASSETS_DIR) + "/")

RICH = (
    REPLY_MARKDOWN
    + r"""
> [!WARNING]
> The severe arm is **underpowered**.

> plain quote

Inline maths $E = mc^2$ and \(\alpha_i \leq \beta\), but prices $5 and $10 stay text.

$$
\sum_{i=1}^{n} x_i^2
$$

1. first ~~struck~~ item with `inline code`
2. a [web link](https://example.com), a [bad one](javascript:alert(1)) and a [file](data/results.csv)

<div align="center">raw <b>html</b><script>steal()</script></div>

![remote](https://example.com/x.png)

---
"""
)


def _blocks(doc: QTextDocument):
    b = doc.begin()
    while b.isValid():
        yield b
        b = b.next()


def _fragments(doc: QTextDocument):
    for block in _blocks(doc):
        it = block.begin()
        while not it.atEnd():
            frag = it.fragment()
            if frag.isValid():
                yield frag
            it += 1


def test_structure_of_a_rich_reply(qapp) -> None:
    doc = rendering.markdown_to_document(RICH, base_url=BASE, dark=False)
    kinds = [rendering.table_kind(t) for t in rendering.iter_tables(doc)]
    # GFM table, the python fence, the caveat quote, the alert, the plain quote — in document order
    assert kinds == ["table", "code", "quote", "alert", "quote"]
    tables = rendering.iter_tables(doc)
    assert (tables[0].rows(), tables[0].columns()) == (4, 4)
    assert rendering.code_language(tables[1]) == "python"
    # numeric columns keep their right alignment
    cell = tables[0].cellAt(1, 2)
    assert "1.9" in doc.toPlainText()
    from PySide6.QtCore import Qt

    assert cell.firstCursorPosition().block().blockFormat().alignment() & Qt.AlignmentFlag.AlignRight

    text = doc.toPlainText()
    assert "Summary" in text and "def logistic" in text and "Warning" in text
    assert "[x]" not in text and "[ ]" not in text and "[!WARNING]" not in text
    markers = {b.text().strip(): b.blockFormat().marker() for b in _blocks(doc) if b.textList() is not None}
    from PySide6.QtGui import QTextBlockFormat

    assert markers["fitted all three conditions"] == QTextBlockFormat.MarkerType.Checked
    assert markers["replicate at 0.5% O₂"] == QTextBlockFormat.MarkerType.Unchecked

    # heading anchors are recorded for an outline / in-document links
    assert isinstance(doc, rendering.MarkdownDocument)
    assert (2, "Summary", "summary") in doc.markdown_headings


def test_code_fence_is_highlighted_with_monospace(qapp) -> None:
    doc = rendering.markdown_to_document("```python\ndef f(x):\n    return 1  # c\n```\n", dark=False)
    colors = set()
    families = set()
    for frag in _fragments(doc):
        if "def" in frag.text() or "return" in frag.text() or "#" in frag.text():
            colors.add(frag.charFormat().foreground().color().name())
            families.update(frag.charFormat().fontFamilies() or [])
    assert len(colors) >= 2, "keywords and comments should get different colours"
    assert rendering.current_theme(False).mono_family in families


def test_inline_formatting_links_and_sanitising(qapp) -> None:
    doc = rendering.markdown_to_document(RICH, base_url=BASE, dark=False)
    anchors = {}
    struck = []
    for frag in _fragments(doc):
        fmt: QTextCharFormat = frag.charFormat()
        if fmt.isAnchor() and fmt.anchorHref():
            anchors[frag.text()] = fmt.anchorHref()
        if fmt.fontStrikeOut():
            struck.append(frag.text())
    assert anchors["web link"] == "https://example.com"
    assert anchors["file"] == "data/results.csv"
    assert "bad one" not in anchors  # javascript: rendered as plain text
    assert "https://example.com/x.png" in anchors.values()  # remote image → link, never fetched
    assert struck == ["struck"]
    text = doc.toPlainText()
    assert "bad one" in text  # markdown-it refuses javascript: itself; the text survives
    assert "steal()" not in text and "<script" not in text and "<div" not in text
    assert "raw html" in text


def test_maths_fallback_and_currency(qapp) -> None:
    rendered = rendering.markdown_to_html("Energy $E = mc^2$; prices $5 and $10.", math_images=False)
    assert "<sup>2</sup>" in rendered.html and "$E" not in rendered.html
    assert "$5 and $10" in rendered.html
    block = rendering.markdown_to_html("$$\n\\frac{a}{b} \\leq \\sqrt{x}\n$$\n", math_images=False).html
    assert 'align="center"' in block and "≤" in block and "√" in block
    assert "\\(" not in rendering.markdown_to_html(r"inline \(\alpha\)", math_images=False).html


def test_breaks_option_and_document_reuse(qapp) -> None:
    doc = rendering.markdown_to_document("line one\nline two", breaks=True)
    assert doc.blockCount() == 1 and doc.toPlainText().strip() == "line one\nline two"  # <br/> inside one block
    soft = rendering.markdown_to_document("line one\nline two")
    assert soft.toPlainText().strip() == "line one line two"
    again = rendering.markdown_to_document("# again", document=doc)
    assert again is doc and doc.toPlainText().strip() == "again"


def test_dark_and_light_use_different_palettes(qapp) -> None:
    light = rendering.markdown_to_html("```python\nx = 1\n```\n`c`", dark=False).html
    dark = rendering.markdown_to_html("```python\nx = 1\n```\n`c`", dark=True).html
    assert light != dark
    t_light, t_dark = rendering.current_theme(False), rendering.current_theme(True)
    assert t_light.code_bg in light and t_dark.code_bg in dark
    assert t_light.pygments_style != t_dark.pygments_style


def test_html_allowlist_unit() -> None:
    clean = md_mod._Renderer.sanitize_html
    assert clean("a<br>b") == "a<br/>b"
    assert clean('<sup class="x">2</sup>') == "<sup>2</sup>"
    assert clean("<img src=x onerror=alert(1)>t") == "t"
    assert clean("<!-- hidden -->v") == "v"
    assert clean("<b>&amp;</b>") == "<b>&amp;</b>"


def test_images_load_off_the_gui_thread(qapp, qtbot) -> None:
    seen_threads: list[str] = []

    def loader(url: QUrl):
        seen_threads.append(threading.current_thread().name)
        return (ASSETS_DIR / "growth_curve.png").read_bytes()

    doc = rendering.MarkdownDocument(resource_loader=loader, max_image_width=160)
    rendering.markdown_to_document("![fig](figures/whatever.png)", base_url=BASE, document=doc)
    browser = QTextBrowser()
    browser.setDocument(doc)
    browser.resize(400, 300)
    with qtbot.waitSignal(doc.imagesLoaded, timeout=5000):
        browser.show()
        doc.documentLayout().documentSize()
    assert seen_threads and all(name != threading.main_thread().name for name in seen_threads)
    url = BASE.resolved(QUrl("figures/whatever.png"))
    image = doc.resource(QTextDocument.ResourceType.ImageResource.value, url)
    assert isinstance(image, QImage) and not image.isNull()
    assert image.width() / image.devicePixelRatio() <= 160


def test_default_loader_reads_local_files_and_svg(qapp, qtbot) -> None:
    doc = rendering.MarkdownDocument()
    rendering.markdown_to_document("![p](pathway.svg)", base_url=BASE, document=doc)
    browser = QTextBrowser()
    browser.setDocument(doc)
    with qtbot.waitSignal(doc.imagesLoaded, timeout=5000):
        browser.show()
        doc.documentLayout().documentSize()
    image = doc.resource(QTextDocument.ResourceType.ImageResource.value, BASE.resolved(QUrl("pathway.svg")))
    assert isinstance(image, QImage) and image.width() >= 300


def test_table_kind_property_is_stamped(qapp) -> None:
    doc = rendering.markdown_to_document("| a |\n|---|\n| 1 |\n\n```\nx\n```\n")
    fmts = [t.format().property(md_mod.TABLE_KIND_PROPERTY) for t in rendering.iter_tables(doc)]
    assert fmts == ["table", "code"]
    assert md_mod.TABLE_KIND_PROPERTY >= QTextFormat.Property.UserProperty


def _twenty_kb_message(seed: int = 0) -> str:
    """~20 KB of realistic mixed markdown with NO repeated paragraphs / code (caches cannot help)."""
    units = []
    k = 0
    while sum(map(len, units)) < 20_000:
        k += 1
        n = seed * 1000 + k
        paras = "".join(
            f"Arm {n}.{j}: the **logistic** fit converges after {n + j} steps; see `fit_{n}_{j}.py` and "
            f"[the data](data/results_{n}.csv). Lactate rises *{1 + (n + j) % 7}.{j}×* under hypoxia, "
            f"and the CI for cohort {n * 7 + j} is wide.\n\n"
            for j in range(4)
        )
        rows = "".join(f"| r{n}-{i} | {(n + i) * 1.5:.1f} | ok {i} |\n" for i in range(12))
        table = "| arm | value | note |\n|---|---:|---|\n" + rows
        body = "".join(f"def f{n}_{i}(x):\n    return x * {n + i}  # scale {i}\n" for i in range(15))
        code = f"```python\n{body}```\n"
        items = "".join(f"- item {n}.{i} with **bold {i}** and `code_{n}_{i}`\n" for i in range(15))
        units.append(f"## Section {n}\n\n{paras}{table}\n{code}\n{items}\n")
    return "".join(units)[:20_000]


def test_twenty_kb_message_renders_under_50ms(qapp, qtbot) -> None:
    """Cold render (nothing memoised) of a unique 20 KB message on the GUI thread.

    ``highlight="deferred"`` (fenced code lexed on a worker, coloured right after) must stay under
    50 ms; the fully synchronous default pays Pygments on top and gets a regression guard.
    """
    assert len(_twenty_kb_message().encode()) >= 19_000
    doc = rendering.MarkdownDocument()
    rendering.markdown_to_document(_twenty_kb_message(99), document=doc)  # warm imports / lexer classes

    def cold(mode: str) -> list[float]:
        samples = []
        for i in range(7):
            text = _twenty_kb_message(i + (100 if mode == "sync" else 0))  # unique content per sample
            md_mod.clear_render_caches()
            started = time.perf_counter()
            rendering.markdown_to_document(text, document=doc, highlight=mode)
            samples.append((time.perf_counter() - started) * 1000)
            if mode == "deferred":
                with qtbot.waitSignal(doc.codeHighlighted, timeout=5000):
                    pass
        return samples

    deferred, sync = cold("deferred"), cold("sync")
    print(
        f"20 KB cold render: deferred best {min(deferred):.1f} / median {statistics.median(deferred):.1f} ms; "
        f"sync best {min(sync):.1f} / median {statistics.median(sync):.1f} ms"
    )
    assert min(deferred) < 50, deferred
    assert min(sync) < 100, sync
    assert [rendering.table_kind(t) for t in rendering.iter_tables(doc)].count("code") >= 5


def test_deferred_highlighting_colours_code_after_the_worker_and_drops_stale_results(qapp, qtbot) -> None:
    md_mod.clear_render_caches()
    doc = rendering.MarkdownDocument()
    source = "```python\ndef deferred_case(x):\n    return 'v'  # c\n```\n"
    rendering.markdown_to_document(source, document=doc, highlight="deferred", dark=False)
    (table,) = rendering.iter_tables(doc)
    start = table.cellAt(0, 0).firstCursorPosition().position()

    def colours() -> set[str]:
        return {
            f.charFormat().foreground().color().name()
            for f in _fragments(doc)
            if f.position() >= start and f.charFormat().hasProperty(QTextFormat.Property.ForegroundBrush)
        }

    assert not colours()  # plain until the worker finishes
    with qtbot.waitSignal(doc.codeHighlighted, timeout=5000):
        pass
    assert len(colours()) >= 3 and not doc.isUndoAvailable()
    # now memoised: a deferred re-render colours synchronously
    rendering.markdown_to_document(source, document=doc, highlight="deferred", dark=False)
    assert len(colours()) >= 3
    # a newer render supersedes a pending deferred one: the stale result is discarded
    md_mod.clear_render_caches()
    rendering.markdown_to_document("```python\nstale_case = 1\n```\n", document=doc, highlight="deferred")
    rendering.markdown_to_document("plain *text* now", document=doc)
    qtbot.wait(300)
    assert doc.toPlainText().strip() == "plain text now" and not rendering.iter_tables(doc)
    with pytest.raises(ValueError):
        rendering.markdown_to_document("x", highlight="later")


def test_streaming_rerender_of_a_long_message_reuses_parsed_paragraphs(qapp) -> None:
    """Re-rendering a 20 KB message with a new tail (the streaming case) skips unchanged paragraphs."""
    text = _twenty_kb_message(7)
    doc = rendering.MarkdownDocument()
    md_mod.clear_render_caches()
    rendering.markdown_to_document(text, document=doc)
    samples = []
    for i in range(7):
        text += f" more {i}"
        started = time.perf_counter()
        rendering.markdown_to_document(text, document=doc)
        samples.append((time.perf_counter() - started) * 1000)
    print(f"20 KB streaming re-render: best {min(samples):.1f} ms")
    assert min(samples) < 40, samples
    assert doc.toPlainText().rstrip().endswith("more 6")


def test_code_box_colours_are_applied_after_import(qapp) -> None:
    source = "def f(x):\n    return 'hi'  # c"
    doc = rendering.markdown_to_document(f"```python\n{source}\n```\n", dark=False)
    (table,) = rendering.iter_tables(doc)
    assert rendering.code_language(table) == "python"
    assert doc.toPlainText().strip() == source
    start = table.cellAt(0, 0).firstCursorPosition().position()
    colours = {
        frag.charFormat().foreground().color().name()
        for frag in _fragments(doc)
        if frag.position() >= start and frag.charFormat().hasProperty(QTextFormat.Property.ForegroundBrush)
    }
    assert len(colours) >= 3, colours  # keyword, string, comment differ
    assert not doc.isModified() and not doc.isUndoAvailable()
    assert "<span style=" in rendering.markdown_to_html(f"```python\n{source}\n```").html  # standalone HTML


def test_task_items_and_alert_markers_are_stripped_before_inline_parsing(qapp) -> None:
    doc = rendering.markdown_to_document("- [x] **done** item\n- [ ] open\n\n> [!TIP]\n> body *here*\n")
    text = doc.toPlainText()
    assert "[x]" not in text and "[ ]" not in text and "[!TIP]" not in text
    assert "done item" in text and "body here" in text
    assert [rendering.table_kind(t) for t in rendering.iter_tables(doc)] == ["alert"]
    # the same paragraph text elsewhere must not inherit a cached strip
    again = rendering.markdown_to_document("[x] **done** item\n")
    assert again.toPlainText().strip() == "[x] done item"


def test_scheme_override_pins_readable_text_colour(qapp) -> None:
    from PySide6.QtGui import QGuiApplication, QPalette

    palette_dark = QGuiApplication.palette().color(QPalette.ColorRole.Base).lightness() < 128
    other = rendering.markdown_to_document("hi `c`\n\n| a |\n|---|\n| b |\n", dark=not palette_dark)
    theme = rendering.current_theme(not palette_dark)
    colours = {f.charFormat().foreground().color().name() for f in _fragments(other) if f.text().strip()}
    assert theme.text in colours
    assert other.rootFrame().frameFormat().background().color().name() == theme.base
    same = rendering.markdown_to_document("hi", dark=palette_dark)  # matching scheme: palette decides
    assert not any(f.charFormat().hasProperty(QTextFormat.Property.ForegroundBrush) for f in _fragments(same))


@pytest.mark.parametrize("dark", [False, True])
def test_screenshot_rich_reply(qapp, qtbot, shot, dark) -> None:
    doc = rendering.markdown_to_document(RICH, base_url=BASE, dark=dark)
    browser = QTextBrowser()
    browser.setOpenLinks(False)
    browser.setDocument(doc)
    browser.resize(640, 1400)
    browser.show()
    qtbot.waitUntil(lambda: all(k not in doc._pending for k in list(doc._pending)) and not doc._pending, timeout=5000)
    path = shot(browser, f"rendering_markdown_{'dark' if dark else 'light'}")
    assert path.exists()
