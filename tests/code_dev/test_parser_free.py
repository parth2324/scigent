"""Owner decision 2026-12-24 ("Region cutting and names, all languages"): code_dev is parser-free.

Structural guard: no module under ``scigent/code_dev`` imports ``ast``, ``tokenize`` or
tree-sitter. Plus parity checks for the parser-free replacements of the two former ``tokenize``
uses (PEP 263 detection and string-interior lines); the stdlib is only the test oracle here.
"""

from __future__ import annotations

import codecs
import io
import re
import tokenize
from pathlib import Path

import pytest

import scigent
from scigent.workspace.buffer import textcodec as tc
from scigent.workspace.buffer.store import BufferStore
from scigent.workspace.buffer.types import BufferLimits

CODE_DEV = Path(scigent.__file__).resolve().parent / "code_dev"

_PARSER_IMPORT = re.compile(
    r"^\s*(?:import\s+(?:ast|tokenize|tree_sitter\w*)\b|from\s+(?:ast|tokenize|tree_sitter\w*)\b\s+import\b)",
    re.M,
)


def test_no_parser_imports_under_code_dev() -> None:
    offenders = [
        f"{p.relative_to(CODE_DEV).as_posix()}: {m.group().strip()}"
        for p in sorted(CODE_DEV.rglob("*.py"))
        for m in _PARSER_IMPORT.finditer(p.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def _stdlib_encoding(data: bytes) -> str:
    try:
        return tokenize.detect_encoding(io.BytesIO(data).readline)[0]
    except SyntaxError:
        return "SyntaxError"


def _ours(data: bytes) -> str:
    try:
        return tc.detect_source_encoding(data)
    except SyntaxError:
        return "SyntaxError"


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"x = 1\n",
        codecs.BOM_UTF8 + b"x = 1\n",
        b"# coding: latin-1\n",
        b"# -*- coding: cp1252 -*-\nx = 1\n",
        b"#!/usr/bin/env python\n# vim: set fileencoding=iso-8859-15 :\n",
        b"\n# coding: cp1252\n",
        b"x = 1\n# coding: cp1252\n",  # a cookie after code is not a cookie
        codecs.BOM_UTF8 + b"# coding: latin-1\n",  # BOM contradicts the cookie
        codecs.BOM_UTF8 + b"# coding: utf-8\n",
        b"# coding: nonsense-codec\n",
        b"caf\xe9 = 1\n",  # not UTF-8, no cookie: CPython reports it when decoding, not here
        b"#\n\xe9 coding: x\n",  # second line not UTF-8
        b"# coding=utf_8_sig\n",
        b"   \r# coding: latin-1\r",  # CR-only: one "line" for readline
        b"\x0c# coding: latin-1",
    ],
)
def test_detect_source_encoding_matches_cpython(data: bytes) -> None:
    assert _ours(data) == _stdlib_encoding(data)


_INTERIOR_CASES = [
    'x = 1\ns = """abc\n  def\nghi"""\ny = 2\n',
    's = "ab\\\ncd"\nz = 1\n',
    'x = f"""a{\n  y\n}b\n"""\nz = 1\n',
    'x = f"""{f"""\ninner\n"""}\nouter\n"""\n',
    'a = 1\rs = """x\r\ny\n"""\rz = 2',
    'x = 1\ns = """abc\ndef\n',
    "x = rb'''\n'''\nd = {'k': '''v\nw'''}\n",
]


@pytest.mark.parametrize("src", _INTERIOR_CASES)
def test_string_interior_lines_match_tokenize_on_samples(src: str) -> None:
    lines = [c for c, _ in tc.split_lines(src)]
    want: set[int] = set()
    fstarts: list[int] = []
    last = 0
    it = iter(lines)  # the tokenize-based oracle the buffer used before the parser-free lexer
    fs = {getattr(tokenize, n) for n in ("FSTRING_START", "TSTRING_START") if hasattr(tokenize, n)}
    fe = {getattr(tokenize, n) for n in ("FSTRING_END", "TSTRING_END") if hasattr(tokenize, n)}

    def readline() -> str:
        try:
            return next(it) + "\n"
        except StopIteration:
            return ""

    try:
        for tok in tokenize.generate_tokens(readline):
            if tok.type == tokenize.STRING and tok.end[0] > tok.start[0]:
                want.update(range(tok.start[0], tok.end[0]))
            elif tok.type in fs:
                fstarts.append(tok.start[0])
            elif tok.type in fe and fstarts:
                s = fstarts.pop()
                want.update(range(s, tok.end[0]))
            if not fstarts:
                last = max(last, tok.end[0])
    except (tokenize.TokenError, SyntaxError):
        want.update(range(last, len(lines)))
    assert tc.string_interior_lines(lines) == frozenset(i for i in want if i < len(lines))


def test_snapshot_view_text_equals_stored_bodies(tmp_path: Path) -> None:
    src = (
        "import os\n\n\nclass C:\n    '''doc'''\n\n    def m(self):  \n        s = '''a\n  b\n'''\n"
        "        return s\t\n\n\ndef f():\n    return 1   \n"
    )
    p = tmp_path / "m.py"
    p.write_bytes(src.encode())
    store = BufferStore(BufferLimits())
    buf = store.open(str(p))
    snap = buf.snapshot()  # fresh state: view_text computes without materialising stored lines
    st = buf.state
    by_key = {buf.rid(n.key): n for n in st.tree.nodes}
    for r in snap.regions:
        node = by_key[r.id]
        if node.kind != "class":
            assert r.text == "\n".join(st.bodies(node))  # bodies() goes through the cached view
            assert r.text == st.view_text(node)  # and the cached path agrees too
