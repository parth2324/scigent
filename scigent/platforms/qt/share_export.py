"""The "Export Share…" handler: ONE implementation behind every entry point (Session menu,
session-rail context menu, the ledger drawer's "Export…" button).

Flow: ``core.export_share(sid)`` runs on a worker (``run_async``; freeze + redaction + render are
CPU-heavy) → the save dialog opens with the export's real file name → the UTF-8 file is written on a
worker → a toast "Exported to <path>" (``MainWindow.show_status``). No preview; tool results are never included (the
export's default). Errors show the ``CoreError`` message.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QStandardPaths
from PySide6.QtWidgets import QFileDialog, QMessageBox, QWidget

from scigent.platforms.qt.contracts import CoreError, CoreFacade, SessionNotFound, ShareExport
from scigent.platforms.qt.workers import run_async

logger = logging.getLogger(__name__)

DIALOG_TITLE = "Export Share"
FILE_FILTER = "HTML files (*.html)"
#: How long the outcome stays on screen (ms).
MESSAGE_MS = 8000

#: The folder the last export was saved to (process lifetime); the next dialog starts there.
_last_dir: str | None = None

Notify = Callable[[str, int], None]


def default_dir() -> str:
    if _last_dir and Path(_last_dir).is_dir():
        return _last_dir
    docs = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
    return docs if docs and Path(docs).is_dir() else str(Path.home())


def _status_notifier(parent: QWidget) -> Notify:
    def notify(text: str, timeout_ms: int) -> None:
        window = parent.window() if parent is not None else None
        # the window's calm transient channel: outcomes are toasts, the in-progress note (no timeout) is
        # only recorded; never ``statusBar()``, which would recreate the removed bar
        show_status = getattr(window, "show_status", None)
        if callable(show_status):
            show_status(text, timeout_ms, toast=bool(text) and timeout_ms > 0, title=DIALOG_TITLE)
        else:
            logger.info("export share: %s", text)

    return notify


#: Shown when the session is missing or not the caller's (the core raises ``SessionNotFound(<id>)``,
#: whose text is only the raw id).
NOT_FOUND_TEXT = "This session no longer exists."


def _error_text(exc: BaseException) -> str:
    if isinstance(exc, SessionNotFound):
        return NOT_FOUND_TEXT
    if isinstance(exc, CoreError):
        return str(exc) or "The share export failed."
    if isinstance(exc, OSError):
        where = exc.filename if exc.filename is not None else "the file"
        return f"Could not write {where}: {exc.strerror or exc}"
    return "The share export failed; see the log."


def _confirm_overwrite(parent: QWidget, path: str) -> bool:
    answer = QMessageBox.question(
        parent,
        DIALOG_TITLE,
        f"{Path(path).name} already exists. Replace it?",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return answer == QMessageBox.StandardButton.Yes


def _write_html(path: str, html: str) -> str:
    Path(path).write_bytes(html.encode("utf-8"))
    return path


def export_share_for(
    core: CoreFacade,
    session_id: str,
    parent: QWidget,
    *,
    notify: Notify | None = None,
) -> None:
    """Export ``session_id`` as a static HTML file the user picks (see the module docstring)."""
    if not session_id:
        return
    show = notify or _status_notifier(parent)

    def on_error(exc: BaseException) -> None:
        logger.warning("share export of %s failed: %s", session_id, exc)
        show(_error_text(exc), MESSAGE_MS)

    def on_exported(export: ShareExport) -> None:
        global _last_dir
        show("", 0)
        suggested = str(Path(default_dir()) / export.filename)
        path, _selected = QFileDialog.getSaveFileName(parent, DIALOG_TITLE, suggested, FILE_FILTER)
        if not path:
            return
        if not Path(path).suffix:
            # The dialog checked for an existing file under the name WITHOUT the suffix (non-native
            # dialogs on Linux/macOS add none), so the overwrite question is asked here.
            path += ".html"
            if Path(path).exists() and not _confirm_overwrite(parent, path):
                return
        _last_dir = str(Path(path).parent)
        if export.report_summary:
            logger.info("share export of %s: %s", session_id, export.report_summary)
        run_async(
            _write_html,
            path,
            export.html,
            on_result=lambda written: show(f"Exported to {written}", MESSAGE_MS),
            on_error=on_error,
            context=parent,
        )

    show("Exporting share…", 0)
    run_async(core.export_share, session_id, on_result=on_exported, on_error=on_error, context=parent)
