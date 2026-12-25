"""Read-only code viewer: Pygments highlighting (``rendering.highlight_code``), line numbers, find, go-to-line.

Highlighting runs on :func:`render_pool` (Pygments → HTML fragment); the GUI thread only imports the
HTML into a ``QPlainTextDocumentLayout`` document (one block per source line, so line numbers are block
numbers). Files above :data:`HIGHLIGHT_LIMIT` characters are shown as plain text.
"""

from __future__ import annotations

import re

from PySide6.QtCore import QRect, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QGuiApplication,
    QKeySequence,
    QPainter,
    QPalette,
    QShortcut,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QPlainTextDocumentLayout,
    QPlainTextEdit,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import rendering
from scigent.platforms.qt.chrome import set_glyph, set_variant
from scigent.platforms.qt.rendering.theme import palette as theme_palette
from scigent.platforms.qt.workers import run_async
from scigent.platforms.qt.workspace._common import render_pool

#: Characters; beyond this, plain text. The highlighted HTML is imported with ``setHtml`` on the GUI
#: thread, so this bounds the GUI stall (0.16 s at this limit on a Windows ARM64 laptop, was 0.68 s
#: at the old 400k limit with a whole-document format merge).
HIGHLIGHT_LIMIT = 120_000
MAX_MATCH_MARKS = 2_000


def _fixed_font():
    return rendering.mono_font()  # the one monospace choice shared with chat code blocks


def _display_text(text: str) -> str:
    """One final newline terminates the last line; it is not an extra (numbered) empty line."""
    return text[:-1] if text.endswith("\n") else text


_PRE_FAMILY = re.compile(r"font-family:'[^']*';\s*")


def _viewer_html(text: str, language: str | None, *, dark: bool) -> str:
    """Worker thread: highlighted HTML without the ``<pre>`` font family, so the document's default
    (fixed UI) font applies everywhere and no whole-document format merge is needed on the GUI thread."""
    return _PRE_FAMILY.sub("", rendering.highlight_code(text, language, dark=dark), count=1)


def _trim_to_line_count(doc: QTextDocument, lines: int) -> None:
    """Drop empty trailing blocks the HTML import adds beyond the source's ``lines`` (one block per line),
    so line numbers match the file exactly. Real blank lines inside ``lines`` are kept."""
    while doc.blockCount() > max(1, lines) and not doc.lastBlock().text():
        cursor = QTextCursor(doc.lastBlock())
        cursor.movePosition(QTextCursor.MoveOperation.PreviousCharacter, QTextCursor.MoveMode.KeepAnchor)
        cursor.removeSelectedText()


def _match_color() -> QColor:
    return theme_palette().color("find_match")


class _LineNumberArea(QWidget):
    def __init__(self, editor: CodeEdit) -> None:
        super().__init__(editor)
        self._editor = editor

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(self._editor.line_number_width(), 0)

    def paintEvent(self, event) -> None:  # noqa: N802
        self._editor.paint_line_numbers(event)


class CodeEdit(QPlainTextEdit):
    """A read-only QPlainTextEdit with a line-number gutter."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setReadOnly(True)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setFont(_fixed_font())
        self.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self._gutter = _LineNumberArea(self)
        self.blockCountChanged.connect(self._update_gutter_width)
        self.updateRequest.connect(self._update_gutter)
        self._update_gutter_width()

    def line_number_width(self) -> int:
        digits = max(3, len(str(max(1, self.blockCount()))))
        return 10 + self.fontMetrics().horizontalAdvance("9") * digits

    def _update_gutter_width(self, *_: object) -> None:
        self.setViewportMargins(self.line_number_width(), 0, 0, 0)

    def _update_gutter(self, rect: QRect, dy: int) -> None:
        if dy:
            self._gutter.scroll(0, dy)
        else:
            self._gutter.update(0, rect.y(), self._gutter.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_gutter_width()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        cr = self.contentsRect()
        self._gutter.setGeometry(QRect(cr.left(), cr.top(), self.line_number_width(), cr.height()))

    def paint_line_numbers(self, event) -> None:
        painter = QPainter(self._gutter)
        pal = self.palette()
        painter.fillRect(event.rect(), pal.color(QPalette.ColorRole.AlternateBase))
        painter.setPen(pal.color(QPalette.ColorRole.PlaceholderText))
        painter.setFont(self.font())
        block = self.firstVisibleBlock()
        number = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())
        height = self.fontMetrics().height()
        width = self._gutter.width() - 5
        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                painter.drawText(0, top, width, height, Qt.AlignmentFlag.AlignRight, str(number + 1))
            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            number += 1
        painter.end()


class FindBar(QWidget):
    """Incremental find for a QPlainTextEdit / QTextEdit: next/prev, match case, n-of-m, highlight all."""

    closed = Signal()

    def __init__(self, editor: QPlainTextEdit | QTextEdit, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._editor = editor
        self.field = QLineEdit()
        self.field.setPlaceholderText("Find")
        self.field.setClearButtonEnabled(True)
        self.case = QCheckBox("Aa")
        self.case.setToolTip("Match case")
        self.prev_btn = QToolButton(toolTip="Previous match (Shift+Enter)")
        self.prev_btn.setAccessibleName("Previous match")
        set_glyph(self.prev_btn, "collapse")  # chevron up
        self.next_btn = QToolButton(toolTip="Next match (Enter)")
        self.next_btn.setAccessibleName("Next match")
        set_glyph(self.next_btn, "expand")  # chevron down
        self.count = QLabel("")
        self.count.setMinimumWidth(70)
        close = QToolButton(toolTip="Close (Esc)")
        close.setAccessibleName("Close find bar")
        set_glyph(close, "close")
        self.close_btn = close
        for btn in (self.prev_btn, self.next_btn, close):
            set_variant(btn, "icon")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(4, 2, 4, 2)
        for w in (self.field, self.case, self.prev_btn, self.next_btn, self.count, close):
            lay.addWidget(w)
        lay.setStretch(0, 1)
        self.field.textChanged.connect(lambda _t: self.search(from_start=True))
        self.case.toggled.connect(lambda _c: self.search(from_start=True))
        self.field.returnPressed.connect(self.find_next)
        self.next_btn.clicked.connect(self.find_next)
        self.prev_btn.clicked.connect(self.find_previous)
        close.clicked.connect(self.close_bar)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self.field, activated=self.close_bar)
        QShortcut(QKeySequence("Shift+Return"), self.field, activated=self.find_previous)
        self._matches: list[QTextCursor] = []
        self.hide()

    # ------------------------------------------------------------------ public
    def open_bar(self) -> None:
        self.show()
        selected = self._editor.textCursor().selectedText()
        if selected and " " not in selected:
            self.field.setText(selected)
        self.field.setFocus()
        self.field.selectAll()
        self.search(from_start=False)

    def close_bar(self) -> None:
        self.hide()
        self._editor.setExtraSelections([])
        self._editor.setFocus()
        self.closed.emit()

    def match_count(self) -> int:
        return len(self._matches)

    def _flags(self, backward: bool = False) -> QTextDocument.FindFlag:
        flags = QTextDocument.FindFlag(0)
        if self.case.isChecked():
            flags |= QTextDocument.FindFlag.FindCaseSensitively
        if backward:
            flags |= QTextDocument.FindFlag.FindBackward
        return flags

    def search(self, *, from_start: bool) -> None:
        needle = self.field.text()
        doc = self._editor.document()
        self._matches = []
        if needle:
            cursor = QTextCursor(doc)
            while len(self._matches) < MAX_MATCH_MARKS:
                cursor = doc.find(needle, cursor, self._flags())
                if cursor.isNull():
                    break
                self._matches.append(QTextCursor(cursor))
        self._mark_all()
        if from_start and self._matches:
            start = self._editor.textCursor()
            start.setPosition(start.selectionStart())
            self._editor.setTextCursor(start)
            self.find_next()
        else:
            self._update_count()

    def find_next(self) -> bool:
        return self._step(backward=False)

    def find_previous(self) -> bool:
        return self._step(backward=True)

    # ------------------------------------------------------------------ internals
    def _step(self, *, backward: bool) -> bool:
        needle = self.field.text()
        if not needle:
            return False
        doc = self._editor.document()
        cursor = doc.find(needle, self._editor.textCursor(), self._flags(backward))
        if cursor.isNull():  # wrap around
            start = QTextCursor(doc)
            if backward:
                start.movePosition(QTextCursor.MoveOperation.End)
            cursor = doc.find(needle, start, self._flags(backward))
        if cursor.isNull():
            self._update_count()
            return False
        self._editor.setTextCursor(cursor)
        self._editor.ensureCursorVisible()
        self._update_count()
        return True

    def _mark_all(self) -> None:
        fmt = QTextCharFormat()
        fmt.setBackground(_match_color())
        sels = []
        for c in self._matches:
            sel = QTextEdit.ExtraSelection()
            sel.cursor = c
            sel.format = fmt
            sels.append(sel)
        self._editor.setExtraSelections(sels)

    def _update_count(self) -> None:
        if not self.field.text():
            self.count.setText("")
            return
        if not self._matches:
            self.count.setText("No results")
            return
        pos = self._editor.textCursor().selectionStart()
        index = next((i for i, c in enumerate(self._matches) if c.selectionStart() == pos), None)
        more = "+" if len(self._matches) >= MAX_MATCH_MARKS else ""
        if index is None:
            self.count.setText(f"{len(self._matches)}{more} matches")
        else:
            self.count.setText(f"{index + 1} of {len(self._matches)}{more}")


class CodeView(QWidget):
    """Code/text viewer: highlighted, line-numbered, with Ctrl+F find and Ctrl+G go-to-line."""

    highlighted = Signal()  # emitted when the highlighted document is installed (tests)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.editor = CodeEdit()
        self.find_bar = FindBar(self.editor)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self.editor, 1)
        lay.addWidget(self.find_bar)
        self._text = ""
        self._language: str | None = None
        self._seq = 0
        self.is_highlighted = False
        self._installed: QTextDocument | None = None
        QShortcut(QKeySequence.StandardKey.Find, self, activated=self.find_bar.open_bar)
        QShortcut(QKeySequence("Ctrl+G"), self, activated=self._ask_goto_line)
        QShortcut(QKeySequence.StandardKey.FindNext, self, activated=self.find_bar.find_next)
        QShortcut(QKeySequence.StandardKey.FindPrevious, self, activated=self.find_bar.find_previous)
        QGuiApplication.styleHints().colorSchemeChanged.connect(self._on_scheme_changed)

    # ------------------------------------------------------------------ content
    def text(self) -> str:
        return self._text

    def language(self) -> str | None:
        return self._language

    def set_code(self, text: str, language: str | None = None, *, keep_position: bool = False) -> None:
        """Show ``text`` immediately as plain text, then swap in the highlighted version when ready."""
        position = self.editor.verticalScrollBar().value() if keep_position else 0
        self._text = text
        self._language = language
        self._seq += 1
        self.is_highlighted = False
        self._install(self._plain_document(_display_text(text)), position)
        if text and len(text) <= HIGHLIGHT_LIMIT:
            self._highlight_async(position)

    def _plain_document(self, text: str) -> QTextDocument:
        doc = QTextDocument(self.editor)
        doc.setDocumentLayout(QPlainTextDocumentLayout(doc))
        doc.setDefaultFont(_fixed_font())
        doc.setPlainText(text)
        return doc

    def _highlight_async(self, position: int) -> None:
        seq = self._seq
        text, language, dark = _display_text(self._text), self._language, rendering.is_dark()

        def done(html: str) -> None:
            if seq != self._seq:
                return
            doc = QTextDocument(self.editor)
            doc.setDocumentLayout(QPlainTextDocumentLayout(doc))
            doc.setDefaultFont(_fixed_font())
            doc.setHtml(html)  # the <pre> carries no font family (stripped on the worker): default font
            _trim_to_line_count(doc, text.count("\n") + 1)
            self._install(doc, self.editor.verticalScrollBar().value() or position)
            self.is_highlighted = True
            self.highlighted.emit()

        run_async(
            _viewer_html,
            text,
            language,
            dark=dark,
            on_result=done,
            context=self,
            pool=render_pool(),
        )

    def _install(self, doc: QTextDocument, position: int) -> None:
        old = self._installed  # only documents WE created (Qt itself deletes the editor's initial one)
        self.editor.setDocument(doc)
        self._installed = doc
        if old is not None and old is not doc:
            old.deleteLater()
        self.editor._update_gutter_width()
        self.editor.verticalScrollBar().setValue(position)
        if self.find_bar.isVisible():
            self.find_bar.search(from_start=False)

    def _on_scheme_changed(self, *_: object) -> None:
        if self._text and len(self._text) <= HIGHLIGHT_LIMIT:
            self._seq += 1
            self._highlight_async(self.editor.verticalScrollBar().value())

    # ------------------------------------------------------------------ navigation
    def line_count(self) -> int:
        return self.editor.blockCount()

    def goto_line(self, line: int) -> None:
        block = self.editor.document().findBlockByNumber(max(0, line - 1))
        if not block.isValid():
            return
        cursor = QTextCursor(block)
        self.editor.setTextCursor(cursor)
        self.editor.centerCursor()

    def current_line(self) -> int:
        return self.editor.textCursor().blockNumber() + 1

    def _ask_goto_line(self) -> None:
        line, ok = QInputDialog.getInt(
            self, "Go to line", f"Line (1–{self.line_count()}):", self.current_line(), 1, max(1, self.line_count())
        )
        if ok:
            self.goto_line(line)
