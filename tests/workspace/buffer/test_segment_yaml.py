"""BUF3: the parser-free YAML cutter (``segment_yaml``): top-level keys as regions, comments
attached to the following key, ``---`` documents, byte-exact tiling."""

from __future__ import annotations

import random
import re

import pytest

from scigent.workspace.buffer import segment_text as st
from scigent.workspace.buffer import segment_yaml as sy
from scigent.workspace.buffer.types import region_id

_EOL = re.compile(r"\r\n|\r|\n")


def _phys(text: str) -> list[str]:
    out: list[str] = []
    pos = 0
    for m in _EOL.finditer(text):
        out.append(text[pos : m.end()])
        pos = m.end()
    if pos < len(text):
        out.append(text[pos:])
    return out


def outline(tree: st.RegionTree) -> list[tuple[str, str, tuple]]:
    return [("::".join(s.render() for s in r.segments), r.kind, r.spans) for r in tree.regions]


def check_tiling(tree: st.RegionTree, text: str) -> None:
    lines = _phys(text)
    assert tree.line_count == len(lines)
    owned = sorted(i for r in tree.regions for a, b in r.spans for i in range(a, b))
    assert owned == list(range(len(lines)))
    assert "".join(lines[i] for i in owned) == text
    ids = [region_id("/abs/f.yaml", *r.segments) for r in tree.regions]
    assert len(set(ids)) == len(ids)


DOC = """\
# file header comment
%YAML 1.2
---
# about name
name: demo   # trailing
on:
  push:
    branches: [main]

# about jobs

jobs:
  build:
    run: |
      echo "a: b"
      # not a key

"quoted key": 1
'it''s': 2
<<: *base
- item at top
...
---
name: second
"""


def test_golden_outline() -> None:
    tree = st.segmenter_for("/r/ci.YML").segment(DOC)
    assert tree.segmenter == "yaml" and not tree.unparsed
    assert outline(tree) == [
        ("@global", "global", ((0, 3), (8, 9), (16, 17), (20, 23))),
        ("name", "section", ((3, 5),)),
        ("on", "section", ((5, 8),)),
        ("jobs", "section", ((9, 16),)),
        ("quoted key", "section", ((17, 18),)),
        ("it's", "section", ((18, 19),)),
        ("__", "section", ((19, 20),)),
        ("name#2", "section", ((23, 24),)),
    ]
    check_tiling(tree, DOC)
    jobs = tree.regions[3]
    assert jobs.title == "jobs" and jobs.extent == (9, 16) and jobs.header == 11


@pytest.mark.parametrize("eol", ["\r\n", "\r"])
def test_other_eols_and_no_final_newline(eol: str) -> None:
    want = outline(sy.segment(DOC))
    other = DOC.replace("\n", eol)
    assert outline(sy.segment(other)) == want
    check_tiling(sy.segment(other), other)
    trimmed = DOC.rstrip("\n")
    assert outline(sy.segment(trimmed)) == want


def test_comments_attach_to_the_following_key_only() -> None:
    src = "a: 1\n# tail of a?\n\n# head of b\nb:\n  - x\n  # inner comment\n  - y\n# trailing\n"
    tree = sy.segment(src)
    assert outline(tree) == [
        ("@global", "global", ((8, 9),)),  # a trailing comment block with no key after it
        ("a", "section", ((0, 1),)),
        ("b", "section", ((1, 8),)),  # both comment lines above b (blank between them) attach to b
    ]
    check_tiling(tree, src)


def test_not_keys() -> None:
    for line in ("- a: 1", "? complex", "[a, b]", "{a: 1}", "  indented: 1", "# c: 1", "---", "...",
                 "%TAG ! x", "url: http://x", "a#b: 1"):  # fmt: skip
        got = sy.key_name(line)
        if line == "url: http://x":
            assert got == "url"
        elif line == "a#b: 1":
            assert got == "a#b"
        else:
            assert got is None, line
    assert sy.key_name("key # comment: x") is None
    assert sy.key_name("-dash: 1") == "-dash"
    assert sy.key_name('"a\\"b": 1') == 'a\\"b'


def test_top_level_sequence_and_flow_documents_are_global() -> None:
    src = "- a\n- b: 1\n  c: 2\n---\n[1, 2]\n"
    assert outline(sy.segment(src)) == [("@global", "global", ((0, 5),))]


def test_forbidden_characters_in_names_are_replaced() -> None:
    src = '"/api/v1": 1\n"a::b": 2\n"@x": 3\n"": 4\n'
    names = [r.segments[0].render() for r in sy.segment(src).regions]
    assert names == ["@global", "_api_v1", "a__b", "_x", "~anon"]


def test_empty_and_validate() -> None:
    assert outline(sy.segment("")) == [("@global", "global", ())]
    assert sy.YamlSegmenter().validate("a: [unclosed") is None


def test_roundtrip_property_random_lines() -> None:
    pieces = ["a: 1", "b:", "  c: 2", "  - x", "- y", "# c", "  # c", "", "---", "...", '"q": 1', "'s': 2",
              "k: |", "  text", "x", "\t", "key: v # c", "\u00e9: 1", "?", ":"]  # fmt: skip
    rng = random.Random("yaml")
    for _ in range(400):
        lines = [rng.choice(pieces) for _ in range(rng.randint(0, 25))]
        text = "".join(line + rng.choice(["\n", "\r\n", "\r"]) for line in lines)
        if lines and rng.random() < 0.3:
            text = text.rstrip("\r\n")
        check_tiling(sy.segment(text), text)
