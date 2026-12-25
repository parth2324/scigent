"""SVG/PDF/image helpers, the link policy, and the LaTeX fallback."""

from __future__ import annotations

import threading

import pytest
from PySide6.QtCore import QSize, QUrl

from scigent.platforms.qt import rendering
from scigent.platforms.qt.fake_core import ASSETS_DIR
from scigent.platforms.qt.rendering import media
from scigent.platforms.qt.rendering.texmath import tex_to_html

SVG = (ASSETS_DIR / "pathway.svg").read_bytes()
PDF = ASSETS_DIR / "report_brief.pdf"
PNG = ASSETS_DIR / "growth_curve.png"


# ----------------------------------------------------------------------------------------- svg
def test_svg_device_pixel_ratio_and_aspect(qapp) -> None:
    hi = rendering.render_svg(SVG, QSize(180, 100), device_pixel_ratio=2.0)
    assert hi.size() == QSize(360, 200) and hi.devicePixelRatio() == 2.0
    boxed = rendering.render_svg(SVG, QSize(400, 400), keep_aspect=True)
    assert boxed.size() == QSize(400, 400)
    assert boxed.pixelColor(200, 5).alpha() == 0  # letterboxed: top band stays transparent
    assert media.svg_default_size(SVG) == QSize(360, 200)
    pm = rendering.svg_pixmap(SVG, QSize(90, 50), 1.0)
    assert pm.size() == QSize(90, 50)


# ----------------------------------------------------------------------------------------- pdf
def test_pdf_cache_sizes_text_and_threads(qapp) -> None:
    rendering.clear_pdf_cache()
    sizes = rendering.pdf_page_sizes(PDF)
    assert len(sizes) == 2 and sizes[0] == pytest.approx((612.0, 792.0))
    first = rendering.render_pdf_page(PDF, 0, scale=0.5)
    again = rendering.render_pdf_page(PDF, 0, scale=0.5)
    assert first.size() == again.size() == QSize(306, 396)
    assert first.cacheKey() != 0 and len(media._PDF_PAGES) == 1  # served from the page cache
    assert isinstance(rendering.pdf_page_text(PDF, 0), str)
    with pytest.raises(IndexError):
        rendering.pdf_page_text(PDF, 9)

    # pdfium is not thread-safe: concurrent renders must still all succeed (lock-serialised)
    results: list[QSize] = []
    errors: list[BaseException] = []

    def work(i: int) -> None:
        try:
            results.append(rendering.render_pdf_page(PDF.read_bytes(), i % 2, scale=0.25 + 0.05 * i).size())
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert not errors and len(results) == 6
    rendering.clear_pdf_cache()
    assert not media._PDF_PAGES and not media._PDF_DOCS


def test_pdf_file_is_not_held_open(qapp, tmp_path) -> None:
    copy = tmp_path / "r.pdf"
    copy.write_bytes(PDF.read_bytes())
    rendering.render_pdf_page(copy, 0, scale=0.2)
    copy.unlink()  # would fail on Windows if pdfium kept a handle
    assert not copy.exists()
    rendering.clear_pdf_cache()


# -------------------------------------------------------------------------------------- images
def test_image_helpers(qapp) -> None:
    small = rendering.image_from_file(PNG, max_size=QSize(160, 160))
    assert small.width() == 160
    full = rendering.image_from_file(PNG)
    assert full.size() == QSize(320, 200)
    scaled = rendering.scaled_for_display(full, 100, 2.0)
    assert scaled.width() == 200 and scaled.devicePixelRatio() == 2.0
    assert rendering.scaled_for_display(full, 1000) is full
    svg_img = rendering.image_from_file(ASSETS_DIR / "pathway.svg", max_size=QSize(180, 180))
    assert svg_img.width() == 180
    assert rendering.fit_size(QSize(400, 200), QSize(100, 100)) == QSize(100, 50)
    assert rendering.fit_size(QSize(40, 20), QSize(100, 100)) == QSize(40, 20)


# --------------------------------------------------------------------------------------- links
BASE = QUrl.fromLocalFile("C:/ws/session/" if not str(ASSETS_DIR).startswith("/") else "/ws/session/")


@pytest.mark.parametrize(
    ("href", "kind", "path"),
    [
        ("https://example.com/a?b=1", "external", ""),
        ("mailto:someone@example.com", "external", ""),
        ("#summary", "anchor", "summary"),
        ("data/results.csv", "workspace", "data/results.csv"),
        ("./figures/../figures/x.png#p2", "workspace", "figures/x.png"),
        ("data%20dir/a.md", "workspace", "data dir/a.md"),
    ],
)
def test_resolve_link_allows(href: str, kind: str, path: str) -> None:
    target = rendering.resolve_link(href, BASE)
    assert target is not None and target.kind == kind
    if path:
        assert target.path == path


@pytest.mark.parametrize(
    "href",
    [
        "javascript:alert(1)",
        "JaVaScRiPt:alert(1)",
        "java\tscript:alert(1)",
        "data:text/html,<b>x</b>",
        "vbscript:x",
        "../../etc/passwd",
        "/etc/passwd",
        "C:/Windows/system32",
        "\\\\server\\share\\x",
        "file:///C:/Windows/win.ini",
        "https://",
        "",
    ],
)
def test_resolve_link_refuses(href: str) -> None:
    assert rendering.resolve_link(href, BASE) is None


def test_file_url_inside_workspace_is_allowed() -> None:
    inside = QUrl.fromLocalFile(BASE.toLocalFile() + "data/x.csv").toString()
    target = rendering.resolve_link(inside, BASE)
    assert target is not None and target.kind == "workspace" and target.path == "data/x.csv"


# ---------------------------------------------------------------------------------------- math
@pytest.mark.parametrize(
    ("tex", "needles"),
    [
        (r"\alpha + \beta", ["α", "β"]),
        (r"x^2 + y_i", ["<sup>2</sup>", "<sub><i>i</i></sub>"]),
        (r"\frac{a+b}{c}", ["⁄"]),
        (r"\sqrt{x}", ["√"]),
        (r"\mathbb{R}^n", ["ℝ"]),
        (r"\sum_{i=1}^{n} x_i \leq \infty", ["∑", "≤", "∞"]),
        (r"\text{rate} = \hat{k}", ["rate", "k\u0302"]),
        (r"\unknowncmd{x}", ["\\unknowncmd"]),
        (r"\left( x \right)", ["(", ")"]),
    ],
)
def test_tex_unicode_fallback(tex: str, needles: list[str]) -> None:
    out = tex_to_html(tex)
    for needle in needles:
        assert needle in out, (tex, out)
    assert "left" not in out


def test_tex_display_and_malformed_input_never_raise() -> None:
    assert 'align="center"' in tex_to_html(r"\frac{1}{2}", display=True)
    for bad in (r"\frac{", "{{{", "^", r"\sqrt[", "}", "_"):
        assert isinstance(tex_to_html(bad), str)


# ------------------------------------------------------------------------------- exif orientation
@pytest.mark.parametrize("orientation", range(1, 9))
def test_image_from_bytes_applies_exif_orientation_like_pillow(qapp, orientation: int) -> None:
    image_mod = pytest.importorskip("PIL.Image")
    ops = pytest.importorskip("PIL.ImageOps")
    import io

    src = image_mod.new("RGB", (80, 40))
    quadrants = {(0, 0): (255, 0, 0), (40, 0): (0, 255, 0), (0, 20): (0, 0, 255), (40, 20): (255, 255, 0)}
    for (x, y), colour in quadrants.items():
        src.paste(colour, (x, y, x + 40, y + 20))
    exif = image_mod.Exif()
    exif[0x0112] = orientation
    buf = io.BytesIO()
    src.save(buf, "JPEG", quality=95, exif=exif.tobytes())
    data = buf.getvalue()

    assert media._exif_orientation(data) == orientation
    expected = ops.exif_transpose(image_mod.open(io.BytesIO(data))).convert("RGB")
    got = rendering.image_from_bytes(data)
    assert (got.width(), got.height()) == expected.size
    for fx, fy in ((0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75)):
        x, y = int(expected.width * fx), int(expected.height * fy)
        want = expected.getpixel((x, y))
        have = got.pixelColor(x, y)
        assert all(abs(a - b) < 40 for a, b in zip(want, (have.red(), have.green(), have.blue()), strict=True))


def test_image_from_bytes_decodes_concurrently_with_gui_rendering(qapp) -> None:
    """Regression: worker-thread decodes used to deadlock against GUI-thread rendering (Python QBuffer)."""
    from PySide6.QtWidgets import QApplication

    data = PNG.read_bytes()
    results: list[bool] = []

    def work() -> None:
        for _ in range(40):
            results.append(not rendering.image_from_bytes(data).isNull())

    threads = [threading.Thread(target=work) for _ in range(4)]
    for t in threads:
        t.start()
    for _ in range(40):
        rendering.markdown_to_document("# t\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n```python\nx = 1\n```")
        QApplication.processEvents()
    for t in threads:
        t.join(20)
    assert not any(t.is_alive() for t in threads)
    assert len(results) == 160 and all(results)
