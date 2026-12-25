"""repair_streaming_markdown and the incremental PygmentsHighlighter."""

from __future__ import annotations

import random

import pytest
from PySide6.QtGui import QTextCursor, QTextDocument
from PySide6.QtWidgets import QPlainTextEdit

from scigent.platforms.qt import rendering
from scigent.platforms.qt.rendering.code import PygmentsHighlighter


# ------------------------------------------------------------------------- streaming repair
@pytest.mark.parametrize(
    ("partial", "expected"),
    [
        ("a **b", "a **b**"),
        ("a `co", "a `co`"),
        ("see [the docs](http://exa", "see the docs"),
        ("cost is $", "cost is "),
        ("done.\n\nnext ~~x", "done.\n\nnext ~~x~~"),
        ("```py\nx = '**'", "```py\nx = '**'"),
        ("plain text", "plain text"),
    ],
)
def test_repair_streaming_markdown(partial: str, expected: str) -> None:
    assert rendering.repair_streaming_markdown(partial) == expected


# ---------------------------------------------------------------------------------- highlighter
PY_SRC = '''"""Module docstring
spanning lines."""
import os


def f(x, y=2):
    """Doc."""
    s = 'text'  # comment
    return x + y * 3


class C:
    value = f"{os.sep}"
'''

C_SRC = """#include <stdio.h>
/* a block
   comment */
int main(void) {
    int x = 1; // line
    char *s = "str";
    return x;
}
"""


def _char_formats(doc: QTextDocument) -> list[dict[int, tuple]]:
    out = []
    b = doc.begin()
    while b.isValid():
        per: dict[int, tuple] = {}
        for r in b.layout().formats():
            key = (r.format.foreground().color().name(), r.format.fontWeight(), r.format.fontItalic())
            for k in range(r.start, r.start + r.length):
                per[k] = key
        out.append(per)
        b = b.next()
    return out


def _fresh(text: str, language: str) -> list[dict[int, tuple]]:
    from PySide6.QtWidgets import QApplication

    editor = QPlainTextEdit()
    editor.setPlainText(text)
    PygmentsHighlighter(editor.document(), language=language, dark=False)  # parented to the document
    QApplication.processEvents()  # QSyntaxHighlighter's first pass is deferred
    return _char_formats(editor.document())


@pytest.mark.parametrize(("src", "language"), [(PY_SRC, "python"), (C_SRC, "c")])
def test_incremental_highlighting_matches_a_fresh_pass_after_random_edits(qapp, src, language) -> None:
    editor = QPlainTextEdit()
    editor.setPlainText(src * 3)
    doc = editor.document()
    hl = PygmentsHighlighter(doc, language=language, dark=False)
    assert hl.lexer_name.lower().startswith(language[0])
    rng = random.Random(7)
    cursor = QTextCursor(doc)
    pieces = ['"""', "'", "\n", "x", "/*", "*/", "#", " ", "(", '"', "//"]
    for _ in range(120):
        pos = rng.randrange(max(1, doc.characterCount() - 1))
        cursor.setPosition(pos)
        if rng.random() < 0.3:
            cursor.movePosition(
                QTextCursor.MoveOperation.Right,
                QTextCursor.MoveMode.KeepAnchor,
                min(3, doc.characterCount() - 1 - pos),
            )
            cursor.removeSelectedText()
        else:
            cursor.insertText(rng.choice(pieces))
        qapp.processEvents()  # deferred re-highlights of earlier blocks
    qapp.processEvents()
    assert _char_formats(doc) == _fresh(doc.toPlainText(), language)


def test_single_line_edit_relexes_locally(qapp) -> None:
    editor = QPlainTextEdit()
    editor.setPlainText(PY_SRC * 40)
    doc = editor.document()
    calls: list[int] = []

    class Counting(PygmentsHighlighter):
        def highlightBlock(self, text):  # noqa: N802
            calls.append(self.currentBlock().blockNumber())
            super().highlightBlock(text)

    Counting(doc, language="python", dark=False)
    qapp.processEvents()
    calls.clear()
    block = doc.findBlockByNumber(300)
    cursor = QTextCursor(block)
    cursor.insertText("y = 1; ")
    qapp.processEvents()
    assert 1 <= len(calls) <= 3, calls

    calls.clear()
    QTextCursor(doc.findBlockByNumber(5)).insertText('"""')  # opens a string: state propagates
    qapp.processEvents()
    assert len(calls) > 10


def test_scheme_switch_and_language_switch(qapp) -> None:
    editor = QPlainTextEdit()
    editor.setPlainText(PY_SRC)
    hl = PygmentsHighlighter(editor.document(), language="python", dark=False)
    qapp.processEvents()
    light = _char_formats(editor.document())
    hl.set_dark(True)
    dark = _char_formats(editor.document())
    assert light != dark
    hl.set_language("text")
    assert all(not per for per in _char_formats(editor.document()))
    hl.set_language(filename="x.py")
    assert hl.lexer_name == "Python"


def test_markdown_source_highlighting_and_size_limit(qapp) -> None:
    editor = QPlainTextEdit()
    editor.setPlainText("# Title\n\nSome *em* and `code`.\n\n```python\nx = 1\n```\n")
    PygmentsHighlighter(editor.document(), language="markdown", dark=False)
    qapp.processEvents()
    assert any(_char_formats(editor.document())[0].values())
    big = QPlainTextEdit()
    big.setPlainText("x = 1\n" * 50)
    PygmentsHighlighter(big.document(), language="python", max_chars=100)
    qapp.processEvents()
    assert all(not per for per in _char_formats(big.document()))


def test_highlight_code_html_and_guessing(qapp) -> None:
    html_out = rendering.highlight_code("#!/usr/bin/env python\nimport os\nprint(os.sep)\n")
    assert "<pre" in html_out and "<span style=" in html_out
    assert "&lt;b&gt;" in rendering.highlight_code("<b>", "text")
