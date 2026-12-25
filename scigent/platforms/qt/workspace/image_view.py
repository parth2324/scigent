"""Image / SVG viewer with fit, 100 % and zoom. Decoding and SVG re-rasterisation run on ``render_pool``."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QImage, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QScrollArea, QToolButton, QVBoxLayout, QWidget

from scigent.platforms.qt import rendering
from scigent.platforms.qt.chrome import set_glyph, set_variant
from scigent.platforms.qt.workers import run_async
from scigent.platforms.qt.workspace._common import render_pool

ZOOM_STEPS = (0.1, 0.25, 0.33, 0.5, 0.67, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 4.0, 6.0, 8.0)


def _decode(data: bytes, mime: str | None) -> QImage:
    return rendering.image_from_bytes(data, mime)


def _rasterise_svg(data: bytes, width: int, height: int) -> QImage:
    return rendering.render_svg(data, QSize(width, height))


class ImageView(QWidget):
    """Shows one raster image or SVG. ``fit`` mode tracks the viewport; zoom snaps to :data:`ZOOM_STEPS`."""

    loaded = Signal()
    rendered = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.fit_btn = QToolButton(text="Fit", checkable=True, checked=True, toolTip="Fit to window")
        self.actual_btn = QToolButton(text="100%", toolTip="Actual size")
        self.zoom_out_btn = QToolButton(text="−", toolTip="Zoom out (Ctrl+-)")
        self.zoom_in_btn = QToolButton(text="+", toolTip="Zoom in (Ctrl++)")
        set_glyph(self.zoom_in_btn, "plus")
        set_glyph(self.zoom_out_btn, "minus")  # a glyph like its neighbour, not a text "−" of another weight
        self.zoom_out_btn.setAccessibleName("Zoom out")
        self.zoom_in_btn.setAccessibleName("Zoom in")
        for btn in (self.fit_btn, self.actual_btn):
            set_variant(btn, "flat")
        for btn in (self.zoom_out_btn, self.zoom_in_btn):
            set_variant(btn, "icon")
        self.zoom_label = QLabel("")
        self.info_label = QLabel("")
        bar = QHBoxLayout()
        bar.setContentsMargins(4, 2, 4, 2)
        for w in (self.fit_btn, self.actual_btn, self.zoom_out_btn, self.zoom_in_btn, self.zoom_label):
            bar.addWidget(w)
        bar.addStretch(1)
        bar.addWidget(self.info_label)
        self.canvas = QLabel()
        self.canvas.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scroll = QScrollArea()
        self.scroll.setWidget(self.canvas)
        self.scroll.setWidgetResizable(True)
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)  # sits inside a rounded pane
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addLayout(bar)
        lay.addWidget(self.scroll, 1)

        self.fit_btn.toggled.connect(self._on_fit_toggled)
        self.actual_btn.clicked.connect(lambda: self.set_zoom(1.0))
        self.zoom_in_btn.clicked.connect(self.zoom_in)
        self.zoom_out_btn.clicked.connect(self.zoom_out)
        QShortcut(QKeySequence.StandardKey.ZoomIn, self, activated=self.zoom_in)
        QShortcut(QKeySequence.StandardKey.ZoomOut, self, activated=self.zoom_out)

        self._image = QImage()
        self._svg: bytes | None = None
        self._zoom = 1.0
        self._fit = True
        self._seq = 0
        self._svg_timer = QTimer(self, singleShot=True, interval=80)
        self._svg_timer.timeout.connect(self._rerender_svg)

    # ------------------------------------------------------------------ load
    def set_image(self, image: QImage) -> None:
        self._svg = None
        self._image = image
        self._after_load()

    def load_bytes(self, data: bytes, mime: str | None = None) -> None:
        """Decode off the GUI thread; shows the image when ready (``loaded`` fires)."""
        is_svg = bool(mime and "svg" in mime) or data.lstrip()[:5] in (b"<?xml", b"<svg ")
        self._seq += 1
        seq = self._seq
        self.canvas.setText("Loading…")

        def done(image: QImage) -> None:
            if seq != self._seq:
                return
            self._svg = data if is_svg else None
            self._image = image
            self._after_load()

        run_async(_decode, data, mime, on_result=done, context=self, pool=render_pool())

    def _after_load(self) -> None:
        if self._image.isNull():
            self.canvas.setPixmap(QPixmap())
            self.canvas.setText("This image could not be decoded.")
            self.info_label.setText("")
        else:
            kind = "SVG" if self._svg is not None else "image"
            self.info_label.setText(f"{kind} · {self._image.width()} × {self._image.height()}")
            self._apply()
        self.loaded.emit()

    # ------------------------------------------------------------------ zoom
    @property
    def zoom(self) -> float:
        return self._zoom

    @property
    def fit(self) -> bool:
        return self._fit

    def image(self) -> QImage:
        return self._image

    def displayed_size(self) -> QSize:
        pm = self.canvas.pixmap()
        return pm.size() / pm.devicePixelRatio() if pm is not None and not pm.isNull() else QSize()

    def set_zoom(self, zoom: float) -> None:
        self._fit = False
        self.fit_btn.blockSignals(True)
        self.fit_btn.setChecked(False)
        self.fit_btn.blockSignals(False)
        self._zoom = max(ZOOM_STEPS[0], min(ZOOM_STEPS[-1], zoom))
        self._apply()

    def zoom_in(self) -> None:
        self.set_zoom(next((z for z in ZOOM_STEPS if z > self._zoom + 1e-6), ZOOM_STEPS[-1]))

    def zoom_out(self) -> None:
        self.set_zoom(next((z for z in reversed(ZOOM_STEPS) if z < self._zoom - 1e-6), ZOOM_STEPS[0]))

    def set_fit(self, fit: bool = True) -> None:
        self.fit_btn.setChecked(fit)

    def _on_fit_toggled(self, checked: bool) -> None:
        self._fit = checked
        self._apply()

    def _fit_zoom(self) -> float:
        if self._image.isNull():
            return 1.0
        avail = self.scroll.viewport().size() - QSize(8, 8)
        if avail.width() <= 0 or avail.height() <= 0:
            return 1.0
        z = min(avail.width() / self._image.width(), avail.height() / self._image.height())
        return z if self._svg is not None else min(1.0, z)  # SVG may upscale crisply; rasters do not

    def _apply(self) -> None:
        if self._image.isNull():
            return
        if self._fit:
            self._zoom = self._fit_zoom()
        self.zoom_label.setText(f"{round(self._zoom * 100)}%")
        target = QSize(
            max(1, round(self._image.width() * self._zoom)), max(1, round(self._image.height() * self._zoom))
        )
        dpr = self.devicePixelRatioF() or 1.0
        if self._svg is not None and (abs(self._zoom - 1.0) > 1e-3 or dpr != 1.0):
            # Show a fast scaled preview now; re-rasterise crisply off-thread.
            self._set_pixmap(
                self._image.scaled(
                    target, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                )
            )
            self._svg_timer.start()
        elif target == self._image.size():
            self._set_pixmap(self._image)
            self.rendered.emit()
        else:
            self._set_pixmap(
                self._image.scaled(
                    target, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                )
            )
            self.rendered.emit()

    def _set_pixmap(self, image: QImage, dpr: float = 1.0) -> None:
        pm = QPixmap.fromImage(image)
        pm.setDevicePixelRatio(dpr)
        self.canvas.setPixmap(pm)

    def _rerender_svg(self) -> None:
        if self._svg is None or self._image.isNull():
            return
        dpr = self.devicePixelRatioF() or 1.0
        w = max(1, round(self._image.width() * self._zoom * dpr))
        h = max(1, round(self._image.height() * self._zoom * dpr))
        self._seq += 1
        seq = self._seq

        def done(image: QImage) -> None:
            if seq == self._seq and not image.isNull():
                self._set_pixmap(image, dpr)
                self.rendered.emit()

        run_async(_rasterise_svg, self._svg, w, h, on_result=done, context=self, pool=render_pool())

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._fit and not self._image.isNull():
            self._apply()
