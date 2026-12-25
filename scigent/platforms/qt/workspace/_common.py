"""Shared building blocks for the workspace panels.

* :class:`SessionPanel` — follows ``hub.activeSessionChanged``, reloads (debounced) on the
  ``workspaceChanged`` aspects it cares about, and runs core calls through :meth:`SessionPanel.call`,
  which drops results that arrive after the session changed or after a newer call of the same key.
* :class:`WorkspaceTextBrowser` — a ``QTextBrowser`` for rendered markdown whose relative images
  (``figures/x.png``) are fetched through the core OFF the GUI thread and patched in when they arrive;
  relative links open in the viewer, web links in the system browser.
* Thread pools: file/DB IO goes to ``workers.io_pool``; image decoding to :func:`render_pool`; every
  pdfium call to :func:`pdf_pool` (one thread — pdfium is not thread-safe).
"""

from __future__ import annotations

import logging
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QSize, Qt, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QGuiApplication, QImage, QPalette, QTextDocument
from PySide6.QtWidgets import (
    QDockWidget,
    QLabel,
    QSizePolicy,
    QTabWidget,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import chrome, rendering
from scigent.platforms.qt.contracts import CoreFacade, FileContent
from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.rendering.theme import SHAPE
from scigent.platforms.qt.rendering.theme import status_color as theme_status_color
from scigent.platforms.qt.rendering.theme import status_text_color as theme_status_text_color
from scigent.platforms.qt.workers import run_async

logger = logging.getLogger(__name__)

_POOLS: dict[str, QThreadPool] = {}
_POOLS_LOCK = threading.Lock()


def _pool(name: str, threads: int) -> QThreadPool:
    with _POOLS_LOCK:
        pool = _POOLS.get(name)
        if pool is None:
            pool = _POOLS[name] = QThreadPool()
            pool.setObjectName(name)
            pool.setMaxThreadCount(threads)
        return pool


def render_pool() -> QThreadPool:
    """Image decode / SVG rasterisation / thumbnailing (CPU work; kept off the IO pool)."""
    return _pool("scigent-qt-render", 2)


def pdf_pool() -> QThreadPool:
    """Every pdfium call. ONE thread: pdfium keeps global state and is not thread-safe."""
    return _pool("scigent-qt-pdf", 1)


def wait_for_workspace_pools(timeout_ms: int = 5000) -> bool:
    return all(p.waitForDone(timeout_ms) for p in list(_POOLS.values()))


# ------------------------------------------------------------------------------------------ format
def human_size(n: int | None) -> str:
    if n is None or n < 0:
        return "—"
    if n < 1024:
        return f"{n} B"
    value = float(n)
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024.0
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if value >= 10 else f"{value:.1f} {unit}"
    return f"{n} B"  # pragma: no cover


def human_time(epoch: float | None) -> str:
    if not epoch:
        return ""
    from PySide6.QtCore import QDateTime, QLocale

    dt = QDateTime.fromMSecsSinceEpoch(int(epoch * 1000))
    return QLocale().toString(dt, QLocale.FormatType.ShortFormat)


def status_color(status: str, palette: QPalette | None = None, *, text: bool = False) -> QColor:
    """A semantic colour for a status word in the current (light/dark) scheme.

    ``text=True`` returns the text-safe variant (>= 4.5:1) for a status word drawn AS text.
    """
    pick = theme_status_text_color if text else theme_status_color
    s = (status or "").lower()
    if s in {"ready", "established", "completed", "saved", "done", "approved", "a", "added"}:
        return pick("done")
    elif s in {"draft", "noted", "unsaved", "saving", "m", "modified", "pending", "tentative"}:
        return pick("needs_you")
    elif s in {"failed", "conflict", "error", "rejected", "refuted", "d", "deleted", "superseded"}:
        return pick("failed")
    else:
        pal = palette or QGuiApplication.palette()
        return pal.color(QPalette.ColorRole.PlaceholderText)


def make_chip(text: str, status: str | None = None) -> QLabel:
    chip = QLabel()
    set_chip(chip, text, status)
    return chip


def set_chip(chip: QLabel, text: str, status: str | None = None) -> None:
    color = status_color(status if status is not None else text)
    chip.setText(f"<span style='color:{color.name()}'>●</span> {text}" if text else "")
    chip.setTextFormat(Qt.TextFormat.RichText)


def icon_tool(
    label: str,
    tip: str,
    glyphs: tuple[str, ...],
    *,
    fallback_text: str = "",
    checkable: bool = False,
    parent: QWidget | None = None,
) -> QToolButton:
    """A panel-toolbar button: glyph only, borderless until hover (the ``icon`` variant), one square.

    ``glyphs`` is a preference list: the first name :data:`chrome.GLYPH_NAMES` has is drawn. Name the
    action's own glyph; a look-alike stand-in (a "copy" sheet for history) misleads on an icon-only button.
    With none available the button shows ``fallback_text`` (else ``label``). The text stays set either
    way (``text()``), the tooltip carries the words and any shortcut, and ``label`` is the accessible name.
    """
    b = QToolButton(parent)
    b.setText(label)
    b.setToolTip(tip)
    b.setAccessibleName(label)
    b.setCheckable(checkable)
    b.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    chrome.set_variant(b, "icon")
    name = next((g for g in glyphs if g in chrome.GLYPH_NAMES), None)
    if name is not None:
        chrome.set_glyph(b, name, role="muted")
        b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
    else:
        b.setText(fallback_text or label)
        b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
    b.setFixedSize(SHAPE.icon_button, SHAPE.icon_button)  # the app stylesheet would pad it larger
    return b


def raise_dock_of(widget: QWidget) -> None:
    """Bring ``widget`` forward when a panel is asked to show something.

    Works for both hostings the shell may use: a ``QDockWidget`` (shown + raised) and a ``QTabWidget``
    page (e.g. a tabbed side drawer — the hosting tab becomes current). Other ancestors are left alone.
    """
    child: QObject = widget
    w: QObject | None = widget.parent()
    while w is not None:
        tabs = w.parent()  # a QTabWidget's pages live in its internal QStackedWidget
        if isinstance(tabs, QTabWidget) and isinstance(child, QWidget) and tabs.indexOf(child) >= 0:
            tabs.setCurrentWidget(child)
        if isinstance(w, QDockWidget):
            w.show()
            w.raise_()
            return
        child, w = w, w.parent()


class EmptyState(QWidget):
    """A centred grey message (no session, nothing yet, an error)."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.label = QLabel(text)
        self.label.setObjectName("emptyStateLabel")
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setWordWrap(True)
        self.label.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        self.label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        lay = QVBoxLayout(self)
        pad = SHAPE.space_md  # clear of a rounded pane's corners
        lay.setContentsMargins(pad, pad, pad, pad)
        lay.addWidget(self.label)

    def set_text(self, text: str) -> None:
        self.label.setText(text)

    def text(self) -> str:
        return self.label.text()


# ------------------------------------------------------------------------------------------ panel
class SessionPanel(QWidget):
    """Base for a panel that shows one aspect of the ACTIVE session's workspace.

    Subclasses set :attr:`aspects`, implement :meth:`on_session_changed` (clear + reload) and
    :meth:`reload`, and call :meth:`bind` at the end of ``__init__``.
    """

    aspects: tuple[str, ...] = ()
    reload_debounce_ms = 150

    def __init__(self, core: CoreFacade, hub: EventHub, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.core = core
        self.hub = hub
        self.session_id = ""
        self._session_epoch = 0
        self._call_seq: dict[str, int] = {}
        self._reload_timer = QTimer(self)
        self._reload_timer.setSingleShot(True)
        self._reload_timer.setInterval(self.reload_debounce_ms)
        self._reload_timer.timeout.connect(self.reload)
        hub.activeSessionChanged.connect(self._on_active_session)
        hub.workspaceChanged.connect(self._on_workspace_changed)

    def bind(self) -> None:
        """Adopt the hub's current session (call once, at the end of the subclass ``__init__``)."""
        self._on_active_session(self.hub.active_session_id)

    #: While the panel is hidden (a closed drawer, a background tab) session switches and workspace
    #: changes only mark it stale; :meth:`showEvent` catches up. Hidden panels must not compete with
    #: send/interrupt for the IO pool on every switch and every turn end.
    _stale: str | None = None  # None | "reload" | "session"

    # ---------------------------------------------------------------- hub
    def _on_active_session(self, session_id: str) -> None:
        if session_id == self.session_id and self._session_epoch:
            return
        self.session_will_change(self.session_id, session_id)
        self.session_id = session_id
        self._session_epoch += 1
        self._reload_timer.stop()
        if not self.isVisible():
            self._stale = "session"
            return
        self._stale = None
        self.on_session_changed(session_id)

    def _on_workspace_changed(self, session_id: str, aspect: str) -> None:
        if session_id and session_id == self.session_id and aspect in self.aspects:
            if not self.isVisible():
                self._stale = self._stale or "reload"
                return
            self.on_aspect_changed(aspect)

    def showEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        stale, self._stale = self._stale, None
        if stale == "session":
            self.on_session_changed(self.session_id)
        elif stale == "reload":
            self.schedule_reload()

    def on_aspect_changed(self, aspect: str) -> None:
        self.schedule_reload()

    def schedule_reload(self) -> None:
        self._reload_timer.start()

    # ---------------------------------------------------------------- hooks
    def session_will_change(self, old: str, new: str) -> None:  # pragma: no cover - default no-op
        """Called before the switch (e.g. flush unsaved edits for ``old``)."""

    def on_session_changed(self, session_id: str) -> None:
        self.reload()

    def reload(self) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    # ---------------------------------------------------------------- core calls
    def call(
        self,
        key: str,
        fn: Callable[..., Any],
        *args: Any,
        on_result: Callable[[Any], None],
        on_error: Callable[[BaseException], None] | None = None,
        pool: QThreadPool | None = None,
        **kwargs: Any,
    ) -> None:
        """``run_async`` that only delivers the LATEST call of ``key`` for the CURRENT session."""
        seq = self._call_seq.get(key, 0) + 1
        self._call_seq[key] = seq
        epoch = self._session_epoch

        def current() -> bool:
            return epoch == self._session_epoch and self._call_seq.get(key) == seq

        def ok(result: Any) -> None:
            if current():
                on_result(result)

        def err(exc: BaseException) -> None:
            if not current():
                return
            if on_error is not None:
                on_error(exc)
            else:
                logger.warning("%s: %s failed: %s", type(self).__name__, key, exc)

        run_async(fn, *args, on_result=ok, on_error=err, context=self, pool=pool, **kwargs)


def error_text(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


# ------------------------------------------------------------------------------------------ IO helpers
def read_image(core: CoreFacade, session_id: str, path: str, max_side: int | None = None) -> QImage:
    """Worker-thread helper: read a workspace image/SVG and decode it (optionally bounded)."""
    content = core.read_file(session_id, path)
    return decode_image(content, max_side)


def decode_image(content: FileContent, max_side: int | None = None) -> QImage:
    data = content.data if content.data is not None else (content.text or "").encode("utf-8")
    if content.kind == "svg" or (content.mime and "svg" in content.mime):
        image = rendering.render_svg(data)
        if max_side and not image.isNull() and max(image.width(), image.height()) > max_side:
            size = image.size().scaled(QSize(max_side, max_side), Qt.AspectRatioMode.KeepAspectRatio)
            image = rendering.render_svg(data, size)  # re-rasterise: crisp, not a downscale
        return image
    image = rendering.image_from_bytes(data, content.mime)
    if max_side and not image.isNull() and max(image.width(), image.height()) > max_side:
        image = image.scaled(
            max_side, max_side, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
    return image


_TEMP_ROOT: Path | None = None
_TEMP_LOCK = threading.Lock()


def app_temp_subdir(prefix: str) -> Path:
    """A fresh directory under ONE per-process temp root that :func:`cleanup_temp_dir` removes at exit."""
    global _TEMP_ROOT
    with _TEMP_LOCK:
        if _TEMP_ROOT is None or not _TEMP_ROOT.is_dir():
            _TEMP_ROOT = Path(tempfile.mkdtemp(prefix="scigent-qt-"))
        root = _TEMP_ROOT
    return Path(tempfile.mkdtemp(prefix=prefix, dir=root))


def cleanup_temp_dir() -> None:
    """Remove the files materialised for external apps (best effort: a viewer may still hold one)."""
    global _TEMP_ROOT
    import shutil

    with _TEMP_LOCK:
        root, _TEMP_ROOT = _TEMP_ROOT, None
    if root is not None:
        shutil.rmtree(root, ignore_errors=True)


def _materialise(core: CoreFacade, session_id: str, path: str) -> Path:
    local = core.file_path(session_id, path)
    if local is not None and Path(local).exists():
        return Path(local)
    content = core.read_file(session_id, path)
    data = content.data if content.data is not None else (content.text or "").encode("utf-8")
    out_dir = app_temp_subdir("open-")
    out = out_dir / Path(path).name
    out.write_bytes(data)
    return out


def open_externally(
    core: CoreFacade,
    session_id: str,
    path: str,
    *,
    context: QObject | None = None,
    on_error: Callable[[BaseException], None] | None = None,
    opener: Callable[[QUrl], bool] | None = None,
) -> None:
    """Open a workspace file with the system's default app (path resolved/materialised off-thread)."""
    open_url = opener or QDesktopServices.openUrl

    def done(local: Path) -> None:
        open_url(QUrl.fromLocalFile(str(local)))

    run_async(_materialise, core, session_id, path, on_result=done, on_error=on_error, context=context)


def write_bytes(target: str | Path, data: bytes) -> Path:
    """Worker-thread helper for "Save as…"."""
    p = Path(target)
    p.write_bytes(data)
    return p


# ------------------------------------------------------------------------------------------ text browser
_IMAGE_RESOURCE = int(QTextDocument.ResourceType.ImageResource.value)


def _as_int(value: Any) -> int:
    return int(getattr(value, "value", value))


class WorkspaceTextBrowser(QTextBrowser):
    """Rendered markdown whose relative images load through the core, off the GUI thread."""

    fileLinkActivated = Signal(str)  # workspace-relative path

    MAX_IMAGE_WIDTH = 720

    def __init__(self, core: CoreFacade, hub: EventHub, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.core = core
        self.hub = hub
        self.session_id = ""
        self._images: dict[str, QImage] = {}
        self._pending: set[str] = set()
        self._placeholder = QImage(1, 1, QImage.Format.Format_ARGB32)
        self._placeholder.fill(Qt.GlobalColor.transparent)
        self._last_markdown: str | None = None
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.anchorClicked.connect(self._on_anchor)

    def set_session(self, session_id: str) -> None:
        if session_id != self.session_id:
            self.session_id = session_id
            self._images.clear()
            self._pending.clear()

    def set_markdown(self, markdown: str, *, keep_scroll: bool = True) -> None:
        bar = self.verticalScrollBar()
        pos = bar.value()
        self._last_markdown = markdown
        rendering.markdown_to_document(markdown, document=self.document())
        self._apply_cached_images()
        if keep_scroll:
            bar.setValue(min(pos, bar.maximum()))

    def rerender(self) -> None:
        if self._last_markdown is not None:
            self.set_markdown(self._last_markdown)

    # -------------------------------------------------------------- images
    @staticmethod
    def _workspace_path(url: QUrl) -> str | None:
        if url.scheme() in ("", "file") and not url.isEmpty():
            path = url.path() if url.scheme() == "file" else url.toString(QUrl.UrlFormattingOption.RemoveQuery)
            if path.startswith("./"):
                path = path[2:]
            if url.scheme() == "file" and Path(path).is_absolute():
                return None  # absolute local file: let Qt load it itself
            return path.lstrip("/")
        return None

    def loadResource(self, rtype: int, url: QUrl) -> Any:  # noqa: N802 - Qt override
        if _as_int(rtype) == _IMAGE_RESOURCE:
            path = self._workspace_path(url)
            if path is not None and self.session_id:
                if path in self._images:
                    return self._images[path]
                self._request_image(path, url)
                return self._placeholder
        return super().loadResource(rtype, url)

    def _request_image(self, path: str, url: QUrl) -> None:
        if path in self._pending:
            return
        self._pending.add(path)
        sid = self.session_id

        def ok(image: QImage) -> None:
            self._pending.discard(path)
            if sid != self.session_id:
                return
            if image.isNull():
                return
            if image.width() > self.MAX_IMAGE_WIDTH:
                image = image.scaledToWidth(self.MAX_IMAGE_WIDTH, Qt.TransformationMode.SmoothTransformation)
            self._images[path] = image
            self.document().addResource(_IMAGE_RESOURCE, url, image)
            self._relayout()

        def err(exc: BaseException) -> None:
            self._pending.discard(path)
            logger.info("preview image %s unavailable: %s", path, exc)

        run_async(read_image, self.core, sid, path, None, on_result=ok, on_error=err, context=self)

    def _apply_cached_images(self) -> None:
        doc = self.document()
        for path, image in self._images.items():
            doc.addResource(_IMAGE_RESOURCE, QUrl(path), image)

    def _relayout(self) -> None:
        doc = self.document()
        doc.markContentsDirty(0, doc.characterCount())
        self.viewport().update()

    def image_paths_loaded(self) -> list[str]:
        return sorted(self._images)

    # -------------------------------------------------------------- links
    def _on_anchor(self, url: QUrl) -> None:
        if url.scheme() in ("http", "https", "mailto"):
            QDesktopServices.openUrl(url)
            return
        if url.toString().startswith("#"):
            self.scrollToAnchor(url.fragment())
            return
        path = self._workspace_path(url)
        if path:
            self.fileLinkActivated.emit(path)
            if self.session_id:
                self.hub.request_open_file(self.session_id, path)
