"""BUF3: Markdown heading segmenter, whole-file segmenter, unbufferable classifier, registry."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from scigent.workspace.buffer import segment_text as st
from scigent.workspace.buffer.types import BufferLimits, Segment, Unbufferable, parse_region_id

MD = "/repo/docs/guide.md"


def _tiles(tree: st.RegionTree) -> None:
    """Every line is owned by exactly one region; spans are ordered and in range."""
    owned = sorted(s for r in tree.regions for s in r.spans)
    pos = 0
    for a, b in owned:
        assert a == pos and b >= a
        pos = b
    assert pos == tree.line_count


def _outline(tree: st.RegionTree) -> list[tuple[str, int, int]]:
    return [(r.id(MD).split("::", 1)[1], r.start, r.end) for r in tree.regions]


@pytest.fixture(autouse=True)
def _fresh_registry():
    st._reset_registry_for_tests()
    yield
    st._reset_registry_for_tests()


# --------------------------------------------------------------------------------------------
# Line splitting (plan 02 3.1 rule 7)
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, lines",
    [
        ("", []),
        ("a", ["a"]),
        ("a\n", ["a"]),
        ("a\r\nb\rc\n", ["a", "b", "c"]),
        ("\n\n", ["", ""]),
        ("a\x0cb\u2028c\x85d", ["a\x0cb\u2028c\x85d"]),  # never str.splitlines
    ],
)
def test_split_and_count(text, lines):
    assert st.split_lines(text) == lines
    assert st.count_lines(text) == len(lines)


# --------------------------------------------------------------------------------------------
# Markdown
# --------------------------------------------------------------------------------------------

DOC = """\
---
title: Guide
# not a heading
---
Preamble text.

# Intro
Hello.
## Install
### Windows
#### Deep (stays in body)
Steps.
## Install
Again.
# Usage #
Text
```bash
# comment, not a heading
```
Setext Title
============
Para

Sub Setext
----------
end
"""


def test_markdown_golden_outline():
    tree = st.MarkdownSegmenter().segment(DOC)
    _tiles(tree)
    assert tree.segmenter == "markdown" and not tree.unparsed
    assert _outline(tree) == [
        ("@global", 0, 6),
        ("intro", 6, 8),
        ("intro::install", 8, 9),
        ("intro::install::windows", 9, 12),
        ("intro::install#2", 12, 14),
        ("usage", 14, 19),
        ("setext-title", 19, 23),
        ("setext-title::sub-setext", 23, 26),
    ]
    by_name = {r.name: r for r in tree.regions}
    assert by_name["usage"].title == "Usage"
    assert by_name["windows"].level == 3
    assert by_name["sub-setext"].level == 2
    assert by_name["install#2"].parent == (Segment("intro"),)
    for r in tree.regions[1:]:
        assert r.kind == "section"
        parse_region_id(r.id(MD))  # every id is in the grammar
    assert tree.signature() == (("section", "intro"), ("section", "usage"), ("section", "setext-title"))
    assert tree.signature((Segment("intro"),)) == (("section", "install"), ("section", "install#2"))


def test_markdown_no_headings_is_global_only():
    tree = st.MarkdownSegmenter().segment("just\ntext\n")
    assert _outline(tree) == [("@global", 0, 2)]
    empty = st.MarkdownSegmenter().segment("")
    assert _outline(empty) == [("@global", 0, 0)] and empty.line_count == 0


@pytest.mark.parametrize(
    "text, expected",
    [
        ("#hashtag\n", []),  # ATX needs a space
        ("    # indented code\n", []),
        ("   # three spaces ok\n", ["three-spaces-ok"]),
        ("~~~\n# in tilde fence\n~~~\n# after\n", ["after"]),
        ("````\n```\n# still fenced\n````\n# out\n", ["out"]),
        ("```\n# unclosed fence to EOF\n", []),
        ("\n---\n", []),  # thematic break, not setext
        ("- item\n---\n", []),  # list item is not a setext paragraph
        ("> quote\n---\n", []),
        ("line one\nline two\n===\n", ["line-one-line-two"]),
        ("# C# tips\n", ["c-tips"]),
        ("# Title ##\n", ["title"]),
        ("#\n", ["section"]),  # empty heading
        ("# Ünïcode Ｗide\n", ["ünïcode-wide"]),
        ("---\nno close\n# h\n", ["h"]),  # unclosed front matter is ordinary text
        ("+++\n# toml\n+++\n# real\n", ["real"]),
    ],
)
def test_markdown_heading_rules(text, expected):
    tree = st.MarkdownSegmenter().segment(text)
    _tiles(tree)
    assert [r.name for r in tree.regions[1:]] == expected


def test_markdown_crlf_and_cr():
    for eol in ("\r\n", "\r"):
        tree = st.MarkdownSegmenter().segment(DOC.replace("\n", eol))
        assert _outline(tree) == _outline(st.MarkdownSegmenter().segment(DOC))


def test_markdown_levels_skip_and_dedupe_across_parents():
    text = "### a\n# b\n### a\n## c\n### a\n### a\n"
    tree = st.MarkdownSegmenter().segment(text)
    assert [r.id(MD).split("::", 1)[1] for r in tree.regions] == [
        "@global",
        "a",  # an H3 with no parent is top level
        "b",
        "b::a",
        "b::c",
        "b::c::a",
        "b::c::a#2",
    ]


def test_markdown_max_level():
    tree = st.MarkdownSegmenter(max_level=1).segment("# a\n## b\n# c\n")
    assert [r.name for r in tree.regions[1:]] == ["a", "c"]
    with pytest.raises(ValueError):
        st.MarkdownSegmenter(max_level=0)


def test_markdown_fuzz_never_raises_and_tiles():
    rng = random.Random(1234)
    atoms = ["# h", "## h2", "### h3", "#### h4", "text", "", "===", "---", "```", "~~~",
             "- li", "> q", "    code", "+++", "#", "a # b", "\t# tab"]  # fmt: skip
    for _ in range(400):
        lines = [rng.choice(atoms) for _ in range(rng.randint(0, 30))]
        eol = rng.choice(["\n", "\r\n", "\r"])
        text = eol.join(lines) + rng.choice(["", eol])
        tree = st.MarkdownSegmenter().segment(text)
        _tiles(tree)
        ids = tree.ids(MD)
        assert len(set(ids)) == len(ids)
        assert tree.segmenter == "markdown"


def test_markdown_repo_docs_tile():
    root = Path(__file__).resolve().parents[3]
    files = sorted((root / "docs").rglob("*.md"))[:200]
    for p in files:
        text = p.read_text(encoding="utf-8", errors="replace")
        tree = st.MarkdownSegmenter().segment(text)
        _tiles(tree)
        ids = tree.ids(str(p))
        assert len(set(ids)) == len(ids), p


def test_markdown_validate_is_none():
    assert st.MarkdownSegmenter().validate("```\nunbalanced") is None


def test_heading_slug_never_breaks_grammar():
    for title in ["a::b", "x#2", "@global", "<tag>", "a/b\\c", "  ", "...", "-x-", "a" * 200]:
        slug = st.heading_slug(title)
        Segment(slug)  # raises on forbidden characters / reserved names
        assert len(slug) <= 80


# --------------------------------------------------------------------------------------------
# Whole-file
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("text, n", [("", 0), ("a", 1), ("a\nb\n", 2), ("a\r\nb", 2)])
def test_whole_file(text, n):
    tree = st.WholeFileSegmenter().segment(text)
    _tiles(tree)
    assert tree.line_count == n
    assert [(r.kind, r.spans) for r in tree.regions] == [("global", ((0, n),))]
    assert tree.regions[0].id("/r/x.toml") == "/r/x.toml::@global"
    assert tree.signature() == ()
    assert st.WholeFileSegmenter().validate("{{{") is None


def test_json_validation_opt_in():
    assert st.segmenter_for("/r/a.json").validate("{bad") is None
    strict = st.segmenter_for("/r/a.JSON", validate=True)
    assert strict.name == "json"
    assert strict.validate(json.dumps({"a": 1})) is None
    err = strict.validate('{"a": 1,\n "b": }')
    assert err and err.startswith("line 2")
    assert len(strict.segment('{"a": 1}').regions) == 1


# --------------------------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------------------------


def test_registry_defaults():
    assert st.segmenter_for("/r/README.md").name == "markdown"
    assert st.segmenter_for("C:\\r\\NOTES.MarkDown").name == "markdown"
    for p in ("/r/a.toml", "/r/Makefile", "/r/a.txt", "/r/a.py"):
        assert st.segmenter_for(p).name == "text"  # .py whole-file until BUF2 registers
    # BUF3 built-ins: brace languages and YAML are part of the default extension map.
    assert st.segmenter_for("/r/a.js").name == "brace-js"
    assert st.segmenter_for("/r/A.YML").name == "yaml"
    assert all(isinstance(s, st.Segmenter) for s in (st.MarkdownSegmenter(), st.WholeFileSegmenter()))


class _FakePy:
    name = "python"

    def segment(self, text: str) -> st.RegionTree:
        return st.WholeFileSegmenter("python").segment(text)

    def validate(self, unit_text: str) -> str | None:
        return None


def test_register_and_replace():
    py = _FakePy()
    st.register_segmenter([".py", ".PYI"], py)
    assert st.segmenter_for("/r/m.py") is py and st.segmenter_for("/r/m.pyi") is py
    st.register_segmenter([".py"], py)  # same instance: no-op
    with pytest.raises(ValueError):
        st.register_segmenter([".py"], _FakePy())
    other = _FakePy()
    st.register_segmenter([".py"], other, replace=True)
    assert st.segmenter_for("/r/m.py") is other
    assert st.registered_suffixes()[".py"] == "python"
    with pytest.raises(ValueError):
        st.register_segmenter(["py"], py)
    with pytest.raises(TypeError):
        st.register_segmenter([".x"], object())  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------------
# Unbufferable classifier
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path, data, reason",
    [
        ("/r/a.ipynb", b"{}", "notebook"),
        ("/r/a.png", b"plain", "binary"),
        ("/r/a.dat", b"ab\x00cd", "binary"),
        ("/r/a.txt", b"\xff\xfeh\x00i\x00", None),  # utf-16-le with BOM: NULs are fine
        ("/r/a.txt", b"\xff\xfe\x00\x00h\x00\x00\x00", None),  # utf-32-le BOM
        ("/r/a.txt", b"\xef\xbb\xbfhi", None),
        ("/r/a.txt", "caf\u00e9".encode(), None),
        ("/r/a.txt", b"caf\xe9", "undecodable"),  # latin-1 without a cookie
        ("/r/a.py", b"# -*- coding: cp1252 -*-\nx = '\xe9'\n", None),
        ("/r/a.py", b"# -*- coding: nope-enc -*-\n", "undecodable"),
        ("/r/a.py", b"x = '\xe9'\n", "undecodable"),
        ("/r/a.md", b"", None),
    ],
)
def test_classify_bytes(path, data, reason):
    got = st.classify(path, data)
    if reason is None:
        assert got is None
    else:
        assert got == Unbufferable(path, reason)


def test_classify_limits():
    lim = BufferLimits(max_file_bytes=10, max_file_lines=2)
    assert st.classify("/r/a.txt", b"x" * 11, limits=lim).reason == "too_large"
    assert st.classify("/r/a.txt", b"a\nb\nc", limits=lim).reason == "too_large"
    assert st.classify("/r/a.txt", b"a\nb\n", limits=lim) is None


def test_classify_from_disk(tmp_path):
    ok = tmp_path / "a.md"
    ok.write_bytes(b"# hi\n")
    assert st.classify(str(ok)) is None
    assert st.classify(str(tmp_path / "gone.md")).reason == "missing"
    assert st.classify(str(tmp_path)).reason == "missing"  # a directory is not a file
    big = tmp_path / "big.txt"
    big.write_bytes(b"x" * 64)
    assert st.classify(str(big), limits=BufferLimits(max_file_bytes=32)).reason == "too_large"
    nb = tmp_path / "n.ipynb"  # decided by extension; not read
    assert st.classify(str(nb)).reason == "notebook"
