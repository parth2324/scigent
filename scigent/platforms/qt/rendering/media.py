"""SVG, PDF and raster image helpers. All functions are thread-safe and return ``QImage`` (never
``QPixmap``, which is GUI-thread only) except :func:`svg_pixmap` / :func:`to_pixmap`.

PDF: pdfium is not thread-safe, so every pypdfium2 call is serialised by one process-wide lock.
Opened documents (read into memory, so no file handle is held) and rendered pages are kept in small LRU caches keyed by file identity
(path + mtime + size) or a content hash for ``bytes`` sources.
"""

from __future__ import annotations

import hashlib
import os
import struct
import threading
from collections import OrderedDict
from pathlib import Path

from PySide6.QtCore import QByteArray, QSize, Qt
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter, QPixmap, QTransform

__all__ = [
    "render_svg",
    "svg_pixmap",
    "svg_default_size",
    "render_pdf_page",
    "pdf_page_count",
    "pdf_page_sizes",
    "pdf_page_text",
    "clear_pdf_cache",
    "image_from_bytes",
    "image_from_file",
    "scaled_for_display",
    "to_pixmap",
    "looks_like_svg",
    "fit_size",
]


# ----------------------------------------------------------------------------------------- sizes
def fit_size(size: QSize, bounds: QSize, *, upscale: bool = False) -> QSize:
    """``size`` scaled to fit within ``bounds`` keeping aspect ratio (no upscaling by default)."""
    if size.isEmpty():
        return QSize(bounds)
    if not upscale and size.width() <= bounds.width() and size.height() <= bounds.height():
        return QSize(size)
    return size.scaled(bounds, Qt.AspectRatioMode.KeepAspectRatio)


# ------------------------------------------------------------------------------------------- svg
def looks_like_svg(data: bytes, mime: str | None = None) -> bool:
    if mime and "svg" in mime.lower():
        return True
    head = data[:512].lstrip()
    if head[:2] == b"\x1f\x8b":  # svgz is gzip — only trust it with a mime type
        return False
    return head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in data[:4096])


def svg_default_size(data: bytes) -> QSize:
    from PySide6.QtSvg import QSvgRenderer

    renderer = QSvgRenderer(QByteArray(data))
    return renderer.defaultSize() if renderer.isValid() else QSize()


def render_svg(
    data: bytes,
    size: QSize | None = None,
    *,
    background: QColor | None = None,
    device_pixel_ratio: float = 1.0,
    keep_aspect: bool = False,
) -> QImage:
    """Rasterise SVG bytes. ``size`` (logical px) defaults to the SVG's intrinsic size.

    The image has ``size * device_pixel_ratio`` physical pixels and carries that DPR, so it paints
    crisply at ``size`` on high-DPI screens. ``keep_aspect`` letterboxes into ``size``. Null QImage on
    failure.
    """
    from PySide6.QtSvg import QSvgRenderer

    renderer = QSvgRenderer(QByteArray(data))
    if not renderer.isValid():
        return QImage()
    intrinsic = renderer.defaultSize()
    target = size if size is not None and not size.isEmpty() else intrinsic
    if target.isEmpty():
        target = QSize(512, 512)
    dpr = max(0.1, float(device_pixel_ratio))
    physical = QSize(max(1, round(target.width() * dpr)), max(1, round(target.height() * dpr)))
    image = QImage(physical, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(background if background is not None else Qt.GlobalColor.transparent)
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if keep_aspect and not intrinsic.isEmpty():
            fitted = intrinsic.scaled(physical, Qt.AspectRatioMode.KeepAspectRatio)
            x = (physical.width() - fitted.width()) / 2
            y = (physical.height() - fitted.height()) / 2
            from PySide6.QtCore import QRectF

            renderer.render(painter, QRectF(x, y, fitted.width(), fitted.height()))
        else:
            renderer.render(painter)
    finally:
        painter.end()
    if dpr != 1.0:
        image.setDevicePixelRatio(dpr)
    return image


def svg_pixmap(data: bytes, size: QSize | None = None, device_pixel_ratio: float | None = None) -> QPixmap:
    """GUI-thread convenience: SVG → ``QPixmap`` at the primary screen's DPR (or the given one)."""
    if device_pixel_ratio is None:
        from PySide6.QtGui import QGuiApplication

        screen = QGuiApplication.primaryScreen()
        device_pixel_ratio = screen.devicePixelRatio() if screen is not None else 1.0
    return QPixmap.fromImage(render_svg(data, size, device_pixel_ratio=device_pixel_ratio, keep_aspect=True))


# ------------------------------------------------------------------------------------------- pdf
_PDF_LOCK = threading.RLock()
_PDF_DOCS: OrderedDict[tuple, object] = OrderedDict()
_PDF_PAGES: OrderedDict[tuple, QImage] = OrderedDict()
_PDF_DOC_CAPACITY = 4
_PDF_PAGE_BUDGET_BYTES = 192 * 1024 * 1024
_pdf_page_bytes = 0


def _source_key(source: str | Path | bytes) -> tuple:
    if isinstance(source, (bytes, bytearray, memoryview)):
        return ("bytes", hashlib.blake2b(bytes(source), digest_size=16).hexdigest())
    path = os.path.abspath(os.fspath(source))
    try:
        st = os.stat(path)
        return ("file", path, st.st_mtime_ns, st.st_size)
    except OSError:
        return ("file", path, 0, 0)


def _get_doc(source: str | Path | bytes):
    """Cached ``PdfDocument`` (call with ``_PDF_LOCK`` held)."""
    import pypdfium2 as pdfium

    key = _source_key(source)
    doc = _PDF_DOCS.get(key)
    if doc is not None:
        _PDF_DOCS.move_to_end(key)
        return key, doc
    # Paths are read into memory: holding the file open would block report re-renders on Windows.
    data = bytes(source) if isinstance(source, (bytes, bytearray, memoryview)) else Path(source).read_bytes()
    doc = pdfium.PdfDocument(data)
    _PDF_DOCS[key] = doc
    while len(_PDF_DOCS) > _PDF_DOC_CAPACITY:
        _, old = _PDF_DOCS.popitem(last=False)
        try:
            old.close()
        except Exception:  # noqa: BLE001
            pass
    return key, doc


def clear_pdf_cache() -> None:
    """Close cached documents and drop cached pages (e.g. before deleting/replacing a file on Windows)."""
    global _pdf_page_bytes
    with _PDF_LOCK:
        for doc in _PDF_DOCS.values():
            try:
                doc.close()
            except Exception:  # noqa: BLE001
                pass
        _PDF_DOCS.clear()
        _PDF_PAGES.clear()
        _pdf_page_bytes = 0


def pdf_page_count(source: str | Path | bytes) -> int:
    with _PDF_LOCK:
        _, doc = _get_doc(source)
        return len(doc)


def pdf_page_sizes(source: str | Path | bytes) -> list[tuple[float, float]]:
    """Page sizes in PDF points (1/72 in) — lets a viewer lay out placeholders before rendering."""
    with _PDF_LOCK:
        _, doc = _get_doc(source)
        return [tuple(doc.get_page_size(i)) for i in range(len(doc))]


def pdf_page_text(source: str | Path | bytes, page_index: int) -> str:
    """Plain text of one page (for search / copy); ``""`` when the page has no text layer."""
    with _PDF_LOCK:
        _, doc = _get_doc(source)
        if not 0 <= page_index < len(doc):
            raise IndexError(f"page {page_index} out of range (0..{len(doc) - 1})")
        page = doc[page_index]
        try:
            textpage = page.get_textpage()
            try:
                return textpage.get_text_bounded()
            finally:
                textpage.close()
        finally:
            page.close()


def render_pdf_page(source: str | Path | bytes, page_index: int = 0, *, scale: float = 1.5) -> QImage:
    """Render one PDF page to a QImage (``scale`` 1.0 = 72 dpi). Raises IndexError for a bad page.

    Pages are cached (LRU, ~192 MB budget); the returned image is an implicitly shared copy.
    """
    global _pdf_page_bytes
    import pypdfium2.raw as pdfium_c

    scale = round(float(scale), 4)
    with _PDF_LOCK:
        key, doc = _get_doc(source)
        if not 0 <= page_index < len(doc):
            raise IndexError(f"page {page_index} out of range (0..{len(doc) - 1})")
        page_key = (key, page_index, scale)
        cached = _PDF_PAGES.get(page_key)
        if cached is not None:
            _PDF_PAGES.move_to_end(page_key)
            return QImage(cached)
        page = doc[page_index]
        try:
            bitmap = page.render(scale=scale, force_bitmap_format=pdfium_c.FPDFBitmap_BGRA, rev_byteorder=True)
            try:
                buffer = bytes(bitmap.buffer)
                image = QImage(
                    buffer, bitmap.width, bitmap.height, bitmap.stride, QImage.Format.Format_RGBA8888
                ).copy()  # detach from the Python buffer
            finally:
                bitmap.close()
        finally:
            page.close()
        _PDF_PAGES[page_key] = image
        _pdf_page_bytes += image.sizeInBytes()
        while _pdf_page_bytes > _PDF_PAGE_BUDGET_BYTES and len(_PDF_PAGES) > 1:
            _, old = _PDF_PAGES.popitem(last=False)
            _pdf_page_bytes -= old.sizeInBytes()
        return QImage(image)


# ---------------------------------------------------------------------------------------- images
def _exif_orientation(data: bytes) -> int:
    """The EXIF orientation tag (1..8) of a JPEG, or 1 when absent/unparseable. Pure Python, no Qt."""
    if not data.startswith(b"\xff\xd8"):
        return 1
    pos, n = 2, len(data)
    while pos + 4 <= n and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker in (0xD9, 0xDA):  # end of image / start of scan: no more metadata
            return 1
        seg_len = struct.unpack(">H", data[pos + 2 : pos + 4])[0]
        if marker == 0xE1 and data[pos + 4 : pos + 10] == b"Exif\x00\x00":
            tiff = pos + 10
            order = data[tiff : tiff + 2]
            if order not in (b"II", b"MM"):
                return 1
            e = "<" if order == b"II" else ">"
            try:
                ifd = tiff + struct.unpack(e + "I", data[tiff + 4 : tiff + 8])[0]
                count = struct.unpack(e + "H", data[ifd : ifd + 2])[0]
                for i in range(count):
                    entry = ifd + 2 + 12 * i
                    if struct.unpack(e + "H", data[entry : entry + 2])[0] == 0x0112:
                        value = struct.unpack(e + "H", data[entry + 8 : entry + 10])[0]
                        return value if 1 <= value <= 8 else 1
            except struct.error:
                return 1
            return 1
        pos += 2 + seg_len
    return 1


def _flip(image: QImage, horizontal: bool, vertical: bool) -> QImage:
    if hasattr(image, "flipped"):  # Qt >= 6.9
        orient = Qt.Orientation(0)
        if horizontal:
            orient |= Qt.Orientation.Horizontal
        if vertical:
            orient |= Qt.Orientation.Vertical
        return image.flipped(orient)
    return image.mirrored(horizontal, vertical)  # pragma: no cover - older Qt


def _apply_exif_orientation(image: QImage, orientation: int) -> QImage:
    if image.isNull() or orientation == 1:
        return image
    rotate = {3: 180, 5: 90, 6: 90, 7: 90, 8: 270}.get(orientation, 0)
    if rotate:
        image = image.transformed(QTransform().rotate(rotate))
    if orientation in (2, 5):
        image = _flip(image, True, False)
    elif orientation in (4, 7):
        image = _flip(image, False, True)
    return image


def image_from_bytes(data: bytes, mime: str | None = None) -> QImage:
    """Decode PNG/JPEG/GIF/BMP/WebP… (Qt image plugins) or SVG bytes into a QImage (null on failure).

    EXIF orientation is applied. Animated formats yield their first frame.

    Decoding goes through ``QImage.fromData`` (a C++-owned buffer), never a ``QImageReader`` over a
    QBuffer built in Python: such a wrapper re-takes the GIL inside every virtual ``read()`` while Qt
    may hold an image-handler lock, which deadlocked against the GUI thread when called from workers.
    """
    if looks_like_svg(data, mime):
        return render_svg(data)
    image = QImage.fromData(QByteArray(data))
    return _apply_exif_orientation(image, _exif_orientation(data))


def image_from_file(path: str | Path, *, max_size: QSize | None = None) -> QImage:
    """Decode an image file (incl. SVG), downscaling *while decoding* when ``max_size`` is given."""
    path = os.fspath(path)
    if path.lower().endswith((".svg", ".svgz")):
        data = Path(path).read_bytes()
        size = svg_default_size(data)
        if max_size is not None and not size.isEmpty():
            size = fit_size(size, max_size)
        return render_svg(data, size if not size.isEmpty() else None, keep_aspect=True)
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    if max_size is not None:
        native = reader.size()
        if native.isValid() and (native.width() > max_size.width() or native.height() > max_size.height()):
            reader.setScaledSize(fit_size(native, max_size))
    return reader.read()


def scaled_for_display(image: QImage, max_width: int, device_pixel_ratio: float = 1.0) -> QImage:
    """Downscale ``image`` to at most ``max_width`` logical px, keeping detail for the given DPR."""
    if image.isNull():
        return image
    dpr = max(1.0, float(device_pixel_ratio))
    logical_width = image.width() / image.devicePixelRatio()
    if logical_width <= max_width:
        return image
    out = image.scaledToWidth(int(max_width * dpr), Qt.TransformationMode.SmoothTransformation)
    out.setDevicePixelRatio(dpr)
    return out


def to_pixmap(image: QImage) -> QPixmap:
    """GUI thread only."""
    return QPixmap.fromImage(image)
