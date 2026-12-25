"""The workspace file viewer: :class:`FileView` shows one file (code, text, markdown, CSV, HTML, image,
SVG, PDF).

A file opens as a tab of the chat pane (``shell/center_tabs``; item kind ``file``, registered by
``workspace.panels``) on ``hub.openFileRequested`` (from Files, Artifacts, Ledger, chat links …). Reads go
through ``CoreFacade.read_file`` on the IO pool; Reload re-reads keeping the scroll position.
"""

from __future__ import annotations

import csv
import io
from pathlib import PurePosixPath

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QHBoxLayout,
    QLabel,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import panes
from scigent.platforms.qt.chrome import set_variant
from scigent.platforms.qt.contracts import CoreFacade, FileContent
from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.workers import run_async
from scigent.platforms.qt.workspace._common import (
    EmptyState,
    WorkspaceTextBrowser,
    error_text,
    human_size,
    open_externally,
)
from scigent.platforms.qt.workspace.code_view import CodeView
from scigent.platforms.qt.workspace.image_view import ImageView
from scigent.platforms.qt.workspace.pdf_view import PdfView

CSV_MAX_ROWS = 5_000
#: Coalesces a burst of ``workspaceChanged(files)`` into one re-read.
REFRESH_DEBOUNCE_MS = 150
_TABULAR = {".csv": ",", ".tsv": "\t"}


def parse_table(text: str, delimiter: str) -> list[list[str]]:
    """Worker-thread helper: parse delimited text (first ``CSV_MAX_ROWS`` + 1 rows)."""
    rows: list[list[str]] = []
    for row in csv.reader(io.StringIO(text), delimiter=delimiter):
        rows.append(row)
        if len(rows) > CSV_MAX_ROWS:
            break
    return rows


class FileView(QWidget):
    """Shows one file. Modes (``rendered`` / ``source`` / ``table``) apply to markdown, HTML and CSV.

    ``itemMissing`` fires when the FIRST read fails (the chat-pane tabs drop a restored tab then; a read
    failure after the file was shown is displayed instead).
    """

    contentShown = Signal()
    itemMissing = Signal()

    def __init__(self, core: CoreFacade, hub: EventHub, session_id: str, path: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.core, self.hub, self.session_id, self.path = core, hub, session_id, path
        self.content: FileContent | None = None
        self.mode = ""

        self.path_label = QLabel(path)
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.notice = QLabel("")
        self.notice.setForegroundRole(self.notice.foregroundRole())
        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)
        self._mode_buttons: dict[str, QToolButton] = {}
        self._mode_bar = QHBoxLayout()
        self._mode_bar.setSpacing(0)
        self.reload_btn = QToolButton(text="Reload", toolTip="Read the file again")
        self.open_btn = QToolButton(text="Open externally", toolTip="Open with the system's default app")
        for btn in (self.reload_btn, self.open_btn):
            set_variant(btn, "flat")
        top = QHBoxLayout()
        top.setContentsMargins(6, 4, 6, 4)
        top.addWidget(self.path_label, 1)
        top.addWidget(self.notice)
        top.addLayout(self._mode_bar)
        top.addWidget(self.reload_btn)
        top.addWidget(self.open_btn)

        self.stack = QStackedWidget()
        self.state = EmptyState("Loading…")
        self.stack.addWidget(self.state)
        self._views: dict[str, QWidget] = {}
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addLayout(top)
        lay.addWidget(self.stack, 1)

        self.reload_btn.clicked.connect(lambda: self.load(keep_position=True))
        self.open_btn.clicked.connect(self.open_externally)
        self._seq = 0
        # the session's files changed: re-read (debounced), keeping the scroll position
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(REFRESH_DEBOUNCE_MS)
        self._refresh_timer.timeout.connect(lambda: self.load(keep_position=True))
        hub.workspaceChanged.connect(self._on_workspace_changed)

    def _on_workspace_changed(self, session_id: str, aspect: str) -> None:
        if session_id == self.session_id and aspect == "files" and self.content is not None:
            self._refresh_timer.start()

    # ------------------------------------------------------------------ IO
    def load(self, *, keep_position: bool = False) -> None:
        self._seq += 1
        seq = self._seq
        if self.content is None:
            self.stack.setCurrentWidget(self.state)

        def ok(content: FileContent) -> None:
            if seq == self._seq:
                self.show_content(content, keep_position=keep_position)

        def err(exc: BaseException) -> None:
            if seq == self._seq:
                self.show_error(error_text(exc))
                if self.content is None:
                    self.itemMissing.emit()

        run_async(self.core.read_file, self.session_id, self.path, on_result=ok, on_error=err, context=self)

    def open_externally(self) -> None:
        open_externally(
            self.core, self.session_id, self.path, context=self, on_error=lambda e: self.notice.setText(error_text(e))
        )

    # ------------------------------------------------------------------ display
    def show_error(self, message: str) -> None:
        self.state.set_text(f"Could not open {self.path}\n\n{message}")
        self.stack.setCurrentWidget(self.state)

    def _view(self, name: str, factory) -> QWidget:
        view = self._views.get(name)
        if view is None:
            view = self._views[name] = factory()
            self.stack.addWidget(view)
            panes.flatten_scroll_areas(view)  # created lazily, after the drawer flattened its panel
        return view

    def code_view(self) -> CodeView:
        return self._view("source", CodeView)  # type: ignore[return-value]

    def _set_modes(self, modes: list[tuple[str, str]], default: str) -> None:
        if [m for m, _ in modes] != list(self._mode_buttons):
            for btn in self._mode_buttons.values():
                self.mode_group.removeButton(btn)
                btn.deleteLater()
            self._mode_buttons = {}
            if len(modes) > 1:
                for mode, label in modes:
                    btn = QToolButton(text=label, checkable=True)
                    set_variant(btn, "flat")  # checked = the pressed fill
                    btn.clicked.connect(lambda _c=False, m=mode: self.set_mode(m))
                    self.mode_group.addButton(btn)
                    self._mode_bar.addWidget(btn)
                    self._mode_buttons[mode] = btn
        if self.mode not in dict(modes):
            self.mode = default

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        if mode in self._mode_buttons:
            self._mode_buttons[mode].setChecked(True)
        if mode in self._views:
            self.stack.setCurrentWidget(self._views[mode])

    def show_content(self, content: FileContent, *, keep_position: bool = False) -> None:
        previous = self.content
        self.content = content
        notes = []
        if content.truncated:
            notes.append(f"Truncated — showing the first {human_size(content.size)}")
        kind = content.kind
        suffix = PurePosixPath(self.path).suffix.lower()
        same_text = previous is not None and previous.text == content.text and previous.data == content.data
        if kind == "markdown":
            self._set_modes([("rendered", "Rendered"), ("source", "Source")], "rendered")
            browser = self._view("rendered", lambda: WorkspaceTextBrowser(self.core, self.hub))
            browser.set_session(self.session_id)
            if not same_text:
                browser.set_markdown(content.text or "", keep_scroll=keep_position)
                self.code_view().set_code(
                    content.text or "", content.language or "markdown", keep_position=keep_position
                )
        elif kind == "html":
            self._set_modes([("rendered", "Rendered"), ("source", "Source")], "rendered")
            browser = self._view("rendered", QTextBrowser)
            if not same_text:
                browser.setHtml(content.text or "")
                self.code_view().set_code(content.text or "", "html", keep_position=keep_position)
            notes.append("Simplified HTML rendering")
        elif kind in ("text", "code") and suffix in _TABULAR:
            self._set_modes([("table", "Table"), ("source", "Source")], "table")
            if not same_text:
                self.code_view().set_code(content.text or "", None, keep_position=keep_position)
                self._fill_table(content.text or "", _TABULAR[suffix])
        elif kind in ("text", "code"):
            self._set_modes([("source", "Source")], "source")
            if not same_text:
                self.code_view().set_code(content.text or "", content.language, keep_position=keep_position)
        elif kind in ("image", "svg"):
            self._set_modes([("image", "Image")], "image")
            view = self._view("image", ImageView)
            if not same_text:
                view.load_bytes(content.data or (content.text or "").encode(), content.mime)
        elif kind == "pdf":
            self._set_modes([("pdf", "PDF")], "pdf")
            view = self._view("pdf", PdfView)
            view.open_external = self.open_externally
            if not same_text:
                view.load_bytes(content.data or b"", name=PurePosixPath(self.path).name)
        else:
            self._set_modes([("binary", "Info")], "binary")
            view = self._view("binary", EmptyState)
            view.set_text(
                f"{PurePosixPath(self.path).name}\n{human_size(content.size)} · {content.mime or 'binary'}\n\n"
                "This file type has no preview. Use “Open externally”."
            )
        self.notice.setText(" · ".join(notes))
        self.set_mode(self.mode)
        self.contentShown.emit()

    def _fill_table(self, text: str, delimiter: str) -> None:
        table = self._view("table", QTableWidget)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)

        def fill(rows: list[list[str]]) -> None:
            header, body = (rows[0], rows[1:]) if rows else ([], [])
            capped = len(body) > CSV_MAX_ROWS - 1
            body = body[: CSV_MAX_ROWS - 1]
            width = max([len(header)] + [len(r) for r in body]) if rows else 0
            table.clear()
            table.setColumnCount(width)
            table.setRowCount(len(body))
            table.setHorizontalHeaderLabels(header + [""] * (width - len(header)))
            for r, row in enumerate(body):
                for c, value in enumerate(row):
                    item = QTableWidgetItem(value)
                    if _looks_numeric(value):
                        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    table.setItem(r, c, item)
            table.resizeColumnsToContents()
            if capped:
                self.notice.setText(f"Table shows the first {CSV_MAX_ROWS - 1} rows")

        run_async(parse_table, text, delimiter, on_result=fill, context=self)

    def table(self) -> QTableWidget | None:
        return self._views.get("table")  # type: ignore[return-value]

    def view(self, name: str) -> QWidget | None:
        return self._views.get(name)


def _looks_numeric(value: str) -> bool:
    try:
        float(value)
    except ValueError:
        return False
    return True


# ------------------------------------------------------------------ chat-pane tab kind ("file")
#: An item key names a file of the OWNER session by its path; a file of another session (a figure in a
#: child transcript) is ``@<session id>/<path>``.
_OTHER_SESSION = "@"


def file_key(owner_session_id: str, session_id: str, path: str) -> str:
    """The chat-pane tab key of ``path`` in ``session_id``'s workspace, opened from ``owner_session_id``."""
    path = path.strip().lstrip("/")
    return path if session_id == owner_session_id else f"{_OTHER_SESSION}{session_id}/{path}"


def parse_file_key(owner_session_id: str, key: str) -> tuple[str, str]:
    """``(session id, path)`` of a :func:`file_key`."""
    if key.startswith(_OTHER_SESSION) and "/" in key:
        sid, _, path = key[1:].partition("/")
        if sid and path:
            return sid, path
    return owner_session_id, key


def file_title(key: str) -> str:
    return PurePosixPath(parse_file_key("", key)[1]).name or key


def build_file_view(core: CoreFacade, hub: EventHub, owner_session_id: str, key: str) -> FileView | None:
    """The ``file`` item kind's viewer: a :class:`FileView`, already loading."""
    session_id, path = parse_file_key(owner_session_id, key)
    if not session_id or not path:
        return None
    view = FileView(core, hub, session_id, path)
    view.load()
    return view
