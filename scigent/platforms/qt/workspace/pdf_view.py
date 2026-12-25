"""PDF viewer: pypdfium2 pages → QImage (``rendering.render_pdf_page``), continuous scroll, lazy page
rendering, zoom (fit width / steps), page navigation, open externally and save as.

Every pdfium call runs on :func:`pdf_pool` (one thread). Only the pages near the viewport are rendered,
and only at the current zoom; results for a stale zoom are dropped.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QImage, QKeySequence, QPalette, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import rendering
from scigent.platforms.qt.chrome import set_glyph, set_variant
from scigent.platforms.qt.rendering.theme import palette as theme_palette
from scigent.platforms.qt.workers import run_async
from scigent.platforms.qt.workspace._common import app_temp_subdir, pdf_pool, write_bytes

POINTS_TO_PX = 96.0 / 72.0  # "100 %" shows the page at its physical size on a 96-dpi screen
ZOOM_LEVELS = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0)
FIT_WIDTH = "fit-width"
PAGE_GAP = 12


def pdf_page_sizes(source: bytes) -> list[tuple[float, float]]:
    """Worker-thread helper: page sizes in PDF points."""
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(source)
    try:
        sizes = []
        for i in range(len(doc)):
            page = doc[i]
            try:
                sizes.append(tuple(page.get_size()))
            finally:
                page.close()
        return sizes
    finally:
        doc.close()


class _PageWidget(QLabel):
    def __init__(self, index: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.index = index
        self.rendered_scale: float | None = None
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setAutoFillBackground(True)
        pal = self.palette()
        pal.setColor(QPalette.ColorRole.Window, theme_palette().color("paper"))
        pal.setColor(QPalette.ColorRole.WindowText, theme_palette(dark=False).color("muted"))
        self.setPalette(pal)
        self.setText(f"Page {index + 1}")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)


class PdfView(QWidget):
    """Shows one PDF (bytes). ``open_external`` / ``suggested_name`` are supplied by the owner panel."""

    loaded = Signal(int)  # page count
    pageRendered = Signal(int)
    failed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.prev_btn = QToolButton(toolTip="Previous page (PgUp)")
        self.prev_btn.setAccessibleName("Previous page")
        set_glyph(self.prev_btn, "chevron_left")
        self.next_btn = QToolButton(toolTip="Next page (PgDown)")
        self.next_btn.setAccessibleName("Next page")
        set_glyph(self.next_btn, "chevron_right")
        self.page_spin = QSpinBox()
        self.page_spin.setMinimum(1)
        self.page_spin.setKeyboardTracking(False)
        self.page_total = QLabel("/ 0")
        self.zoom_out_btn = QToolButton(text="−", toolTip="Zoom out (Ctrl+-)")
        self.zoom_combo = QComboBox()
        self.zoom_combo.addItem("Fit width", FIT_WIDTH)
        for z in ZOOM_LEVELS:
            self.zoom_combo.addItem(f"{round(z * 100)}%", z)
        self.zoom_in_btn = QToolButton(text="+", toolTip="Zoom in (Ctrl++)")
        self.open_btn = QToolButton(text="Open externally", toolTip="Open in the system PDF viewer")
        self.save_btn = QToolButton(text="Save as…", toolTip="Save a copy of this PDF")
        set_glyph(self.zoom_in_btn, "plus")
        set_glyph(self.zoom_out_btn, "minus")  # a glyph like its neighbour, not a text "−" of another weight
        self.zoom_out_btn.setAccessibleName("Zoom out")
        self.zoom_in_btn.setAccessibleName("Zoom in")
        for btn in (self.prev_btn, self.next_btn, self.zoom_out_btn, self.zoom_in_btn):
            set_variant(btn, "icon")
        for btn in (self.open_btn, self.save_btn):
            set_variant(btn, "flat")
        bar = QHBoxLayout()
        bar.setContentsMargins(4, 2, 4, 2)
        for w in (self.prev_btn, self.page_spin, self.page_total, self.next_btn):
            bar.addWidget(w)
        bar.addSpacing(12)
        for w in (self.zoom_out_btn, self.zoom_combo, self.zoom_in_btn):
            bar.addWidget(w)
        bar.addStretch(1)
        bar.addWidget(self.open_btn)
        bar.addWidget(self.save_btn)

        self.message = QLabel("")
        self.message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.message.hide()
        self._pages_host = QWidget()
        self._pages_layout = QVBoxLayout(self._pages_host)
        self._pages_layout.setSpacing(PAGE_GAP)
        self._pages_layout.setContentsMargins(PAGE_GAP, PAGE_GAP, PAGE_GAP, PAGE_GAP)
        self._pages_layout.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setWidget(self._pages_host)
        self.scroll.setBackgroundRole(QPalette.ColorRole.Mid)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)  # sits inside a rounded pane

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addLayout(bar)
        lay.addWidget(self.message)
        lay.addWidget(self.scroll, 1)

        self._data: bytes | None = None
        self._sizes: list[tuple[float, float]] = []
        self._pages: list[_PageWidget] = []
        self._zoom_mode: object = FIT_WIDTH
        self._zoom = 1.0
        self._load_seq = 0
        self._inflight: set[tuple[int, float]] = set()
        self.suggested_name = "document.pdf"
        self.open_external: Callable[[], None] | None = None

        self._render_timer = QTimer(self, singleShot=True, interval=40)
        self._render_timer.timeout.connect(self._render_visible)
        self.scroll.verticalScrollBar().valueChanged.connect(self._on_scrolled)
        self.page_spin.valueChanged.connect(lambda v: self.go_to_page(v - 1))
        self.prev_btn.clicked.connect(lambda: self.go_to_page(self.current_page() - 1))
        self.next_btn.clicked.connect(lambda: self.go_to_page(self.current_page() + 1))
        self.zoom_combo.currentIndexChanged.connect(self._on_zoom_combo)
        self.zoom_in_btn.clicked.connect(self.zoom_in)
        self.zoom_out_btn.clicked.connect(self.zoom_out)
        self.open_btn.clicked.connect(self._open_externally)
        self.save_btn.clicked.connect(self._ask_save_as)
        QShortcut(QKeySequence.StandardKey.ZoomIn, self, activated=self.zoom_in)
        QShortcut(QKeySequence.StandardKey.ZoomOut, self, activated=self.zoom_out)
        QShortcut(QKeySequence(Qt.Key.Key_PageDown), self, activated=lambda: self.go_to_page(self.current_page() + 1))
        QShortcut(QKeySequence(Qt.Key.Key_PageUp), self, activated=lambda: self.go_to_page(self.current_page() - 1))
        self._set_enabled(False)

    # ------------------------------------------------------------------ load
    def load_bytes(self, data: bytes, *, name: str = "document.pdf") -> None:
        self._load_seq += 1
        seq = self._load_seq
        self._clear_pages()
        self._data = data
        self.suggested_name = name
        self._show_message("Loading PDF…")

        def ok(sizes: list[tuple[float, float]]) -> None:
            if seq != self._load_seq:
                return
            self._sizes = sizes
            self._build_pages()
            self.loaded.emit(len(sizes))

        def err(exc: BaseException) -> None:
            if seq == self._load_seq:
                self._show_message(f"This PDF could not be opened: {exc}")
                self.failed.emit(str(exc))

        run_async(pdf_page_sizes, data, on_result=ok, on_error=err, context=self, pool=pdf_pool())

    def clear(self) -> None:
        self._load_seq += 1
        self._data = None
        self._clear_pages()
        self._set_enabled(False)

    def page_count(self) -> int:
        return len(self._sizes)

    def data(self) -> bytes | None:
        return self._data

    def _clear_pages(self) -> None:
        for p in self._pages:
            p.deleteLater()
        self._pages = []
        self._sizes = []
        self._inflight.clear()
        self.page_total.setText("/ 0")

    def _show_message(self, text: str) -> None:
        self.message.setText(text)
        self.message.setVisible(bool(text))

    def _set_enabled(self, enabled: bool) -> None:
        for w in (
            self.prev_btn,
            self.next_btn,
            self.page_spin,
            self.zoom_in_btn,
            self.zoom_out_btn,
            self.zoom_combo,
            self.save_btn,
            self.open_btn,
        ):
            w.setEnabled(enabled)

    def _build_pages(self) -> None:
        self._show_message("" if self._sizes else "This PDF has no pages.")
        for i in range(len(self._sizes)):
            page = _PageWidget(i)
            self._pages_layout.addWidget(page, 0, Qt.AlignmentFlag.AlignHCenter)
            self._pages.append(page)
        self.page_spin.blockSignals(True)
        self.page_spin.setMaximum(max(1, len(self._sizes)))
        self.page_spin.setValue(1)
        self.page_spin.blockSignals(False)
        self.page_total.setText(f"/ {len(self._sizes)}")
        self._set_enabled(bool(self._sizes))
        self._apply_zoom()

    # ------------------------------------------------------------------ zoom
    @property
    def zoom(self) -> float:
        return self._zoom

    def set_zoom(self, zoom: float | str) -> None:
        index = self.zoom_combo.findData(zoom)
        if index < 0:
            self._zoom_mode = float(zoom)
            self._apply_zoom()
        else:
            self.zoom_combo.setCurrentIndex(index)
            self._on_zoom_combo(index)

    def zoom_in(self) -> None:
        self.set_zoom(next((z for z in ZOOM_LEVELS if z > self._zoom + 1e-3), ZOOM_LEVELS[-1]))

    def zoom_out(self) -> None:
        self.set_zoom(next((z for z in reversed(ZOOM_LEVELS) if z < self._zoom - 1e-3), ZOOM_LEVELS[0]))

    def _on_zoom_combo(self, index: int) -> None:
        self._zoom_mode = self.zoom_combo.itemData(index)
        self._apply_zoom()

    def _fit_width_zoom(self) -> float:
        if not self._sizes:
            return 1.0
        widest = max(w for w, _ in self._sizes) * POINTS_TO_PX
        avail = self.scroll.viewport().width() - 2 * PAGE_GAP - 4
        return max(0.2, min(4.0, avail / widest)) if avail > 50 else 1.0

    def _apply_zoom(self) -> None:
        anchor_page = self.current_page() if self._pages else 0
        self._zoom = self._fit_width_zoom() if self._zoom_mode == FIT_WIDTH else float(self._zoom_mode)
        for page, (w, h) in zip(self._pages, self._sizes, strict=False):
            size = QSize(round(w * POINTS_TO_PX * self._zoom), round(h * POINTS_TO_PX * self._zoom))
            if page.size() != size:
                page.setFixedSize(size)
                if page.rendered_scale is not None and abs(page.rendered_scale - self._zoom) > 1e-3:
                    pm = page.pixmap()
                    if pm is not None and not pm.isNull():  # stretch the old render until the new one lands
                        page.setPixmap(pm.scaled(size, Qt.AspectRatioMode.KeepAspectRatio))
        self._inflight = {k for k in self._inflight if abs(k[1] - self._zoom) < 1e-3}
        if self._pages:
            QTimer.singleShot(0, lambda: self.go_to_page(anchor_page, render=True))

    # ------------------------------------------------------------------ navigation
    def current_page(self) -> int:
        if not self._pages:
            return 0
        bar = self.scroll.verticalScrollBar()
        probe = bar.value() + self.scroll.viewport().height() // 3
        for page in self._pages:
            if page.geometry().bottom() + PAGE_GAP >= probe:
                return page.index
        return self._pages[-1].index

    def go_to_page(self, index: int, *, render: bool = True) -> None:
        if not self._pages:
            return
        index = max(0, min(len(self._pages) - 1, index))
        self._pages_host.layout().activate()
        self.scroll.verticalScrollBar().setValue(max(0, self._pages[index].geometry().top() - PAGE_GAP))
        self._sync_spin(index)
        if render:
            self._render_timer.start()

    def _sync_spin(self, index: int) -> None:
        self.page_spin.blockSignals(True)
        self.page_spin.setValue(index + 1)
        self.page_spin.blockSignals(False)
        self.prev_btn.setEnabled(index > 0)
        self.next_btn.setEnabled(index < len(self._pages) - 1)

    def _on_scrolled(self, _value: int) -> None:
        if self._pages:
            self._sync_spin(self.current_page())
            self._render_timer.start()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._pages and self._zoom_mode == FIT_WIDTH:
            self._apply_zoom()
        else:
            self._render_timer.start()

    # ------------------------------------------------------------------ rendering
    def visible_pages(self) -> list[int]:
        if not self._pages:
            return []
        top = self.scroll.verticalScrollBar().value()
        bottom = top + self.scroll.viewport().height()
        vis = [p.index for p in self._pages if p.geometry().bottom() >= top and p.geometry().top() <= bottom]
        if not vis:
            vis = [self.current_page()]
        lo, hi = max(0, vis[0] - 1), min(len(self._pages) - 1, vis[-1] + 1)  # one page of lookahead each way
        return list(range(lo, hi + 1))

    def _render_visible(self) -> None:
        if self._data is None:
            return
        zoom = self._zoom
        dpr = self.devicePixelRatioF() or 1.0
        seq = self._load_seq
        for index in self.visible_pages():
            page = self._pages[index]
            if page.rendered_scale is not None and abs(page.rendered_scale - zoom) < 1e-3:
                continue
            key = (index, round(zoom, 4))
            if key in self._inflight:
                continue
            self._inflight.add(key)

            def done(image: QImage, index: int = index, key: tuple[int, float] = key) -> None:
                self._inflight.discard(key)
                if seq != self._load_seq or abs(key[1] - round(self._zoom, 4)) > 1e-3 or image.isNull():
                    return
                pm = QPixmap.fromImage(image)
                pm.setDevicePixelRatio(dpr)
                target = self._pages[index]
                target.setPixmap(pm)
                target.rendered_scale = key[1]
                self.pageRendered.emit(index)

            def failed(exc: BaseException, key: tuple[int, float] = key) -> None:
                self._inflight.discard(key)

            run_async(
                rendering.render_pdf_page,
                self._data,
                index,
                scale=zoom * POINTS_TO_PX * dpr,
                on_result=done,
                on_error=failed,
                context=self,
                pool=pdf_pool(),
            )

    def rendered_pages(self) -> list[int]:
        return [p.index for p in self._pages if p.rendered_scale is not None]

    # ------------------------------------------------------------------ actions
    def _open_externally(self) -> None:
        if self.open_external is not None:
            self.open_external()
        elif self._data is not None:
            self.open_bytes_externally()

    def open_bytes_externally(self) -> None:
        data, name = self._data, self.suggested_name
        if data is None:
            return

        def write() -> Path:
            out = app_temp_subdir("pdf-") / name
            out.write_bytes(data)
            return out

        run_async(write, on_result=lambda p: QDesktopServices.openUrl(QUrl.fromLocalFile(str(p))), context=self)

    def _ask_save_as(self) -> None:
        if self._data is None:
            return
        target, _ = QFileDialog.getSaveFileName(self, "Save PDF as", self.suggested_name, "PDF files (*.pdf)")
        if target:
            self.save_to(target)

    def save_to(self, target: str | Path, on_done: Callable[[Path], None] | None = None) -> None:
        """Write the PDF bytes to ``target`` off the GUI thread."""
        if self._data is None:
            return

        def ok(path: Path) -> None:
            self._show_message("")
            if on_done:
                on_done(path)

        run_async(
            write_bytes,
            target,
            self._data,
            on_result=ok,
            on_error=lambda exc: self._show_message(f"Could not save: {exc}"),
            context=self,
        )
