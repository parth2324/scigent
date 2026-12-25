"""``ImageLightbox``: a figure viewer dialog (fit / 100%, copy, show in workspace, Esc closes).

Shows the cached display-size image at once, then swaps in the full-resolution decode fetched off the
GUI thread (``ImageStore.fetch_full``) for workspace paths, or decodes inline bytes the same way.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication, QImage, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import rendering
from scigent.platforms.qt.chrome import set_variant
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.chat.images import ImageStore
    from scigent.platforms.qt.events import EventHub


class ImageLightbox(QDialog):
    def __init__(
        self,
        store: ImageStore,
        hub: EventHub,
        session_id: str,
        path: str,
        *,
        inline: bytes | None = None,
        mime: str | None = None,
        caption: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("imageLightbox")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(caption or path or "Figure")
        self.setModal(True)
        self._hub, self._session_id, self._path = hub, session_id, path
        self._image = QImage()
        self._fit = True

        self.label = QLabel("Loading…")
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scroll = QScrollArea()
        self.scroll.setWidget(self.label)
        self.scroll.setWidgetResizable(True)
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.caption = QLabel(caption or path)
        self.caption.setWordWrap(True)
        self.caption.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        self.zoom_button = QPushButton("Actual size")
        self.zoom_button.clicked.connect(self.toggle_zoom)
        copy_button = QPushButton("Copy image")
        copy_button.clicked.connect(lambda: QGuiApplication.clipboard().setImage(self._image))
        row = QHBoxLayout()
        row.addWidget(self.zoom_button)
        row.addWidget(copy_button)
        if path:
            show = QPushButton("Show in workspace")
            show.clicked.connect(self._show_in_workspace)
            row.addWidget(show)
        for i in range(row.count()):  # secondary actions: no boundary at rest (UI_POLISH §4.1)
            set_variant(row.itemAt(i).widget(), "flat")
        row.addStretch(1)
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        row.addWidget(close)

        layout = QVBoxLayout(self)
        layout.addWidget(self.scroll, 1)
        layout.addWidget(self.caption)
        layout.addLayout(row)

        screen = QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen is not None else None
        if avail is not None:
            self.resize(int(avail.width() * 0.7), int(avail.height() * 0.75))
        else:
            self.resize(900, 700)

        if path:
            preview = store.get(session_id, path)
            if preview is not None:
                self.set_image(preview)
            store.fetch_full(session_id, path, self.set_image, self._failed, context=self)
        elif inline is not None:
            run_async(
                rendering.image_from_bytes, inline, mime, on_result=self.set_image, on_error=self._failed, context=self
            )

    @property
    def image(self) -> QImage:
        return self._image

    def set_image(self, image: QImage) -> None:
        if image.isNull():
            self._failed(ValueError("unsupported image"))
            return
        self._image = image
        self._render()

    def _failed(self, exc: BaseException) -> None:
        if self._image.isNull():
            self.label.setText(f"Could not load the figure: {exc}")

    def toggle_zoom(self) -> None:
        self._fit = not self._fit
        self.zoom_button.setText("Actual size" if self._fit else "Fit to window")
        self._render()

    def _render(self) -> None:
        if self._image.isNull():
            return
        pix = QPixmap.fromImage(self._image)
        if self._fit:
            vp = self.scroll.viewport().size()
            if pix.width() > vp.width() or pix.height() > vp.height():
                pix = pix.scaled(vp, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        self.label.setPixmap(pix)
        self.scroll.setWidgetResizable(self._fit)

    def resizeEvent(self, event) -> None:  # noqa: N802, ANN001
        super().resizeEvent(event)
        if self._fit:
            self._render()

    def _show_in_workspace(self) -> None:
        self._hub.request_open_file(self._session_id, self._path)
        self.accept()
