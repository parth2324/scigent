"""``ImageStore``: asynchronous, size-bounded cache of decoded figures for the transcript.

Figures are referenced by workspace-relative path (``ImageItem.path`` and markdown ``![](path)``) or
carried inline (``ImageItem.data``). Reading and decoding happen on the IO pool via
:func:`~scigent.platforms.qt.workers.run_async` (``core.read_file`` → ``rendering.image_from_bytes`` →
downscale); the decoded ``QImage`` is delivered on the GUI thread and announced with
:attr:`ImageStore.imageReady`. The cache keeps display-sized images (longest side ≤ ``max_dim``) and
evicts least-recently-used entries beyond ``budget_bytes``; the lightbox fetches full resolution on
demand with :meth:`ImageStore.fetch_full`.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QImage

from scigent.platforms.qt import rendering
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade

ImageKey = tuple[str, str]  # (session_id, path) or ("data:" + item_id, "")

_LOADING = object()
_FAILED = object()


def _decode(data: bytes, mime: str | None, max_dim: int) -> QImage:
    image = rendering.image_from_bytes(data, mime)
    if image.isNull():
        raise ValueError("unsupported or corrupt image")
    if max(image.width(), image.height()) > max_dim:
        image = image.scaled(
            max_dim, max_dim, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
    return image


class ImageStore(QObject):
    """GUI-thread object; every public method must be called on the GUI thread."""

    imageReady = Signal(str, str)  # session_id (or "data:<item_id>"), path ("" for inline data)
    imageFailed = Signal(str, str, str)  # key parts + error message

    def __init__(
        self,
        core: CoreFacade,
        parent: QObject | None = None,
        *,
        max_dim: int = 1600,
        budget_bytes: int = 160 * 1024 * 1024,
    ) -> None:
        super().__init__(parent)
        self._core = core
        self.max_dim = max_dim
        self.budget_bytes = budget_bytes
        self._cache: OrderedDict[ImageKey, object] = OrderedDict()
        self._bytes = 0
        self._errors: dict[ImageKey, str] = {}

    # ------------------------------------------------------------------------------------ queries
    def get(self, session_id: str, path: str) -> QImage | None:
        """The display image for a workspace path, starting a fetch when unknown (None until ready)."""
        key = (session_id, path)
        value = self._cache.get(key)
        if isinstance(value, QImage):
            self._cache.move_to_end(key)
            return value
        if value is None:
            self._fetch_path(key)
        return None

    def get_inline(self, item_id: str, data: bytes, mime: str | None) -> QImage | None:
        key = (f"data:{item_id}", "")
        value = self._cache.get(key)
        if isinstance(value, QImage):
            self._cache.move_to_end(key)
            return value
        if value is None:
            self._cache[key] = _LOADING
            run_async(
                _decode,
                data,
                mime,
                self.max_dim,
                on_result=lambda img, k=key: self._store(k, img),
                on_error=lambda exc, k=key: self._fail(k, exc),
                context=self,
            )
        return None

    def failed(self, session_id: str, path: str) -> str | None:
        """The error message when loading failed, else None."""
        return self._errors.get((session_id, path))

    def is_loading(self, session_id: str, path: str) -> bool:
        return self._cache.get((session_id, path)) is _LOADING

    @property
    def cached_bytes(self) -> int:
        return self._bytes

    def fetch_full(
        self,
        session_id: str,
        path: str,
        on_result: Callable[[QImage], None],
        on_error: Callable[[BaseException], None] | None = None,
        *,
        context: QObject | None = None,
    ) -> None:
        """Full-resolution decode for the lightbox (not cached)."""
        core = self._core

        def job() -> QImage:
            content = core.read_file(session_id, path)
            if content.data is None:
                raise ValueError(f"{path} is not an image")
            return _decode(content.data, content.mime, 8192)

        run_async(job, on_result=on_result, on_error=on_error, context=context or self)

    def clear(self) -> None:
        self._cache.clear()
        self._errors.clear()
        self._bytes = 0

    # ------------------------------------------------------------------------------------ internals
    def _fetch_path(self, key: ImageKey) -> None:
        self._cache[key] = _LOADING
        core, max_dim = self._core, self.max_dim
        session_id, path = key

        def job() -> QImage:
            content = core.read_file(session_id, path)
            if content.data is None:
                raise ValueError(f"{path} is not an image ({content.kind})")
            return _decode(content.data, content.mime, max_dim)

        run_async(
            job,
            on_result=lambda img, k=key: self._store(k, img),
            on_error=lambda exc, k=key: self._fail(k, exc),
            context=self,
        )

    def _store(self, key: ImageKey, image: QImage) -> None:
        old = self._cache.get(key)
        if isinstance(old, QImage):
            self._bytes -= old.sizeInBytes()
        self._cache[key] = image
        self._cache.move_to_end(key)
        self._bytes += image.sizeInBytes()
        self._errors.pop(key, None)
        self._evict()
        self.imageReady.emit(*key)

    def _fail(self, key: ImageKey, exc: BaseException) -> None:
        self._cache[key] = _FAILED
        self._errors[key] = str(exc) or type(exc).__name__
        self.imageFailed.emit(key[0], key[1], self._errors[key])

    def _evict(self) -> None:
        while self._bytes > self.budget_bytes and len(self._cache) > 1:
            for key, value in self._cache.items():
                if isinstance(value, QImage):
                    del self._cache[key]
                    self._bytes -= value.sizeInBytes()
                    break
            else:
                return
