"""The ``artifacts`` panel: a thumbnail grid of the session's declared artifacts (figures, tables, files).

Thumbnails are produced off the GUI thread (read + decode on the IO pool; PDFs on the pdf pool) and
cached per ``(path, updated_at)``. Double-click / Enter opens the artifact full-size in the viewer.
"""

from __future__ import annotations

from PySide6.QtCore import QPoint, QSize, Qt, Signal
from PySide6.QtGui import QGuiApplication, QIcon, QImage, QPainter, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QStackedWidget,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import rendering
from scigent.platforms.qt.contracts import Artifact, CoreFacade, FileContent
from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.rendering.theme import palette as theme_palette
from scigent.platforms.qt.workspace._common import (
    EmptyState,
    SessionPanel,
    error_text,
    human_time,
    open_externally,
    pdf_pool,
    read_image,
)

THUMB = QSize(176, 124)
REF_ROLE = Qt.ItemDataRole.UserRole
PATH_ROLE = Qt.ItemDataRole.UserRole + 1
KIND_ROLE = Qt.ItemDataRole.UserRole + 2

_FILTERS = (
    ("All", None),
    ("Figures", {"image", "svg"}),
    ("Tables & text", {"text", "code", "markdown"}),
    ("Documents", {"pdf", "html"}),
)


def pdf_thumbnail(core: CoreFacade, session_id: str, path: str, max_side: int) -> QImage:
    """Worker-thread helper: read + render in one go (tests / callers without a pool split)."""
    return pdf_thumbnail_from_bytes(core.read_file(session_id, path).data or b"", max_side)


def pdf_thumbnail_from_bytes(data: bytes, max_side: int) -> QImage:
    """Worker-thread helper (pdf pool only): first page of a PDF, scaled to fit ``max_side``."""
    image = rendering.render_pdf_page(data, 0, scale=0.5)
    if not image.isNull() and max(image.width(), image.height()) > max_side:
        image = image.scaled(
            max_side, max_side, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
    return image


def _framed(image: QImage, size: QSize) -> QPixmap:
    """Centre ``image`` on a transparent canvas of ``size`` so the grid stays aligned."""
    canvas = QPixmap(size)
    canvas.fill(Qt.GlobalColor.transparent)
    scaled = image.scaled(size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    painter = QPainter(canvas)
    if image.hasAlphaChannel():  # SVGs: give transparent drawings a paper background
        painter.fillRect(
            (size.width() - scaled.width()) // 2,
            (size.height() - scaled.height()) // 2,
            scaled.width(),
            scaled.height(),
            theme_palette().color("paper"),
        )
    painter.drawImage((size.width() - scaled.width()) // 2, (size.height() - scaled.height()) // 2, scaled)
    painter.end()
    return canvas


class ArtifactsPanel(SessionPanel):
    aspects = ("artifacts",)
    thumbnailReady = Signal(str)  # artifact path

    def __init__(self, core: CoreFacade, hub: EventHub, parent: QWidget | None = None) -> None:
        super().__init__(core, hub, parent)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Filter artifacts…")
        self.filter.setClearButtonEnabled(True)
        # each category entry carries its live count, "Figures (3)" (see ``_update_counts``)
        self.kind_combo = QComboBox()
        self.kind_combo.setAccessibleName("Artifact category")
        # Re-fit to the widest entry whenever a count changes ("Tables & text (12)"): the default
        # AdjustToContentsOnFirstShow froze the width at the bare labels and clipped the "(n)".
        self.kind_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        for label, _kinds in _FILTERS:
            self.kind_combo.addItem(label)
        bar = QHBoxLayout()
        bar.setContentsMargins(4, 4, 4, 2)
        bar.addWidget(self.filter, 1)
        bar.addWidget(self.kind_combo)

        self.grid = QListWidget()
        self.grid.setViewMode(QListView.ViewMode.IconMode)
        self.grid.setIconSize(THUMB)
        self.grid.setResizeMode(QListView.ResizeMode.Adjust)
        self.grid.setMovement(QListView.Movement.Static)
        self.grid.setUniformItemSizes(True)
        self.grid.setWordWrap(True)
        self.grid.setSpacing(8)
        self.grid.setGridSize(QSize(THUMB.width() + 24, THUMB.height() + 64))
        self.grid.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        self.grid.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.empty = EmptyState("Select a session to see its artifacts.")
        self.stack = QStackedWidget()
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.grid)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addLayout(bar)
        lay.addWidget(self.stack, 1)

        self.grid.itemActivated.connect(self._open_item)
        self.grid.customContextMenuRequested.connect(self._context_menu)
        self.filter.textChanged.connect(lambda _t: self._apply_filter())
        self.kind_combo.currentIndexChanged.connect(lambda _i: self._apply_filter())

        self._artifacts: list[Artifact] = []
        self._thumbs: dict[tuple[str, float], QPixmap] = {}
        self._pending: set[tuple[str, float]] = set()
        self._placeholder_icons: dict[str, QIcon] = {}
        self.bind()

    # ------------------------------------------------------------------ data
    def artifacts(self) -> list[Artifact]:
        return list(self._artifacts)

    def on_session_changed(self, session_id: str) -> None:
        self.grid.clear()
        self._artifacts = []
        self._thumbs.clear()
        self._pending.clear()
        self._update_counts(None)
        self.empty.set_text("Select a session to see its artifacts." if not session_id else "Loading…")
        self.stack.setCurrentWidget(self.empty)
        if session_id:
            self.reload()

    def reload(self) -> None:
        if not self.session_id:
            return

        def ok(items: list[Artifact]) -> None:
            self._artifacts = sorted(items, key=lambda a: (-a.updated_at, a.label.lower()))
            self._rebuild()

        def err(exc: BaseException) -> None:
            self.empty.set_text(f"Could not load artifacts: {error_text(exc)}")
            self.stack.setCurrentWidget(self.empty)

        self.call("artifacts", self.core.list_artifacts, self.session_id, on_result=ok, on_error=err)

    def _rebuild(self) -> None:
        selected = {i.data(REF_ROLE) for i in self.grid.selectedItems()}
        self.grid.clear()
        if not self._artifacts:
            self.empty.set_text("No artifacts yet. Figures and tables the agent declares appear here.")
            self.stack.setCurrentWidget(self.empty)
            self._update_counts(None)
            return
        for art in self._artifacts:
            title = art.label or art.path.rsplit("/", 1)[-1]
            text = f"{title}\n{art.caption}" if art.caption else title
            item = QListWidgetItem(self._icon_for(art), text)
            item.setData(REF_ROLE, art.ref)
            item.setData(PATH_ROLE, art.path)
            item.setData(KIND_ROLE, art.kind)
            item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
            tip = [f"<b>{title}</b>", art.path]
            if art.caption:
                tip.insert(1, art.caption)
            if art.updated_at:
                tip.append(f"Updated {human_time(art.updated_at)}")
            item.setToolTip("<br>".join(tip))
            self.grid.addItem(item)
            if art.ref in selected:
                item.setSelected(True)
            self._request_thumbnail(art)
        self.stack.setCurrentWidget(self.grid)
        self._apply_filter()

    def _apply_filter(self) -> None:
        q = self.filter.text().strip().lower()
        kinds = _FILTERS[self.kind_combo.currentIndex()][1]
        texty = [not q or q in (a.label + " " + (a.caption or "") + " " + a.path).lower() for a in self._artifacts]
        for i in range(self.grid.count()):
            art = self._artifacts[i]
            self.grid.item(i).setHidden(not (texty[i] and (kinds is None or art.kind in kinds)))
        # an empty session keeps the bare labels (as ``_rebuild`` leaves them), whatever the filter says
        matching = [a for a, hit in zip(self._artifacts, texty, strict=True) if hit] if self._artifacts else None
        self._update_counts(matching)

    def _update_counts(self, matching: list[Artifact] | None) -> None:
        """Label every category entry with how many artifacts it would show, e.g. "Figures (3)".

        ``matching`` is the artifacts that pass the text filter; ``None`` (no session, nothing loaded, or
        a session with no artifacts) shows the bare labels. The entry for the current category is therefore the shown count.
        """
        for i, (label, kinds) in enumerate(_FILTERS):
            if matching is None:
                text = label
            else:
                n = sum(1 for a in matching if kinds is None or a.kind in kinds)
                text = f"{label} ({n})"
            if self.kind_combo.itemText(i) != text:
                self.kind_combo.setItemText(i, text)

    # ------------------------------------------------------------------ thumbnails
    def _icon_for(self, art: Artifact) -> QIcon:
        pm = self._thumbs.get((art.path, art.updated_at))
        if pm is not None:
            return QIcon(pm)
        return self._placeholder(art.kind)

    def _placeholder(self, kind: str) -> QIcon:
        icon = self._placeholder_icons.get(kind)
        if icon is None:
            std = {
                "dir": QStyle.StandardPixmap.SP_DirIcon,
                "pdf": QStyle.StandardPixmap.SP_FileIcon,
                "text": QStyle.StandardPixmap.SP_FileIcon,
                "code": QStyle.StandardPixmap.SP_FileIcon,
                "markdown": QStyle.StandardPixmap.SP_FileIcon,
            }.get(kind, QStyle.StandardPixmap.SP_FileIcon)
            base = self.style().standardIcon(std).pixmap(48, 48)
            canvas = QPixmap(THUMB)
            canvas.fill(Qt.GlobalColor.transparent)
            painter = QPainter(canvas)
            painter.drawPixmap((THUMB.width() - base.width()) // 2, (THUMB.height() - base.height()) // 2, base)
            painter.end()
            icon = self._placeholder_icons[kind] = QIcon(canvas)
        return icon

    def _request_thumbnail(self, art: Artifact) -> None:
        key = (art.path, art.updated_at)
        if key in self._thumbs or key in self._pending or art.kind not in ("image", "svg", "pdf"):
            return
        # A newer version of the same file supersedes the older request (its result is dropped by
        # ``call``), so forget the older key instead of leaving it pending forever.
        self._pending = {k for k in self._pending if k[0] != art.path}
        self._pending.add(key)
        sid = self.session_id
        max_side = max(THUMB.width(), THUMB.height()) * 2

        def ok(image: QImage) -> None:
            self._pending.discard(key)
            if sid != self.session_id or image.isNull():
                return
            self._thumbs[key] = _framed(image, THUMB)
            for i in range(self.grid.count()):
                item = self.grid.item(i)
                if item.data(PATH_ROLE) == art.path:
                    item.setIcon(QIcon(self._thumbs[key]))
            self.thumbnailReady.emit(art.path)

        def err(_exc: BaseException) -> None:
            self._pending.discard(key)

        if art.kind == "pdf":
            # File IO on the IO pool, then ONLY the pdfium render on the single pdf thread, so the
            # PDF viewer's page renders never queue behind thumbnail reads.
            def render(content: FileContent) -> None:
                self.call(
                    f"thumb:{art.path}",
                    pdf_thumbnail_from_bytes,
                    content.data or b"",
                    max_side,
                    on_result=ok,
                    on_error=err,
                    pool=pdf_pool(),
                )

            self.call(f"thumb:{art.path}", self.core.read_file, sid, art.path, on_result=render, on_error=err)
        else:
            self.call(f"thumb:{art.path}", read_image, self.core, sid, art.path, max_side, on_result=ok, on_error=err)

    def has_thumbnail(self, path: str) -> bool:
        return any(p == path for p, _ in self._thumbs)

    # ------------------------------------------------------------------ actions
    def _open_item(self, item: QListWidgetItem) -> None:
        path = item.data(PATH_ROLE)
        if path and self.session_id:
            self.hub.request_open_file(self.session_id, path)

    def open_artifact(self, ref: str) -> None:
        for i in range(self.grid.count()):
            if self.grid.item(i).data(REF_ROLE) == ref:
                self._open_item(self.grid.item(i))
                return

    def _context_menu(self, pos: QPoint) -> None:
        item = self.grid.itemAt(pos)
        if item is None:
            return
        path = item.data(PATH_ROLE)
        menu = QMenu(self)
        menu.addAction("Open full size", lambda: self._open_item(item))
        menu.addAction("Open externally", lambda: open_externally(self.core, self.session_id, path, context=self))
        menu.addAction("Copy path", lambda: QGuiApplication.clipboard().setText(path))
        menu.exec(self.grid.viewport().mapToGlobal(pos))
