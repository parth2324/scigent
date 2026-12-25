"""One authored home for shared code-dev tool-description text (review finding #30).

No seam composes manifest prose across bundled yamls, so a rule several tools share is stated once,
in the tool it belongs to, and the others refer to that tool by name. This test fails when a
sentence is copied into a second ``scigent/tools/_bundled/code_dev/*.yaml`` description.
"""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

import yaml

MANIFEST_DIR = Path(__file__).resolve().parents[2] / "scigent" / "tools" / "_bundled" / "code_dev"
MIN_WORDS = 8  # shorter clauses ("Refusals: ...") are per-tool result shapes, not shared rules
_REFERENCE = re.compile(r"\bworks as in code_\w+")


def _descriptions() -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted(MANIFEST_DIR.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        out[raw["name"]] = " ".join(str(raw["semantic_description"]).split())
    return out


def _clauses(text: str) -> list[str]:
    return [c.strip().lower() for c in re.split(r"(?<=[.;:])\s+", text) if c.strip()]


def test_no_description_sentence_is_authored_twice() -> None:
    seen: dict[str, set[str]] = defaultdict(set)
    for name, text in _descriptions().items():
        for clause in _clauses(text):
            if len(clause.split()) < MIN_WORDS or "{" in clause or "}" in clause:  # result shapes: per tool
                continue
            if _REFERENCE.search(clause):  # a pointer to the home, the intended way to share
                continue
            seen[clause].add(name)
    dups = {c: sorted(n) for c, n in seen.items() if len(n) > 1}
    assert not dups, f"copied tool-description text; state it in one tool and refer to it: {dups}"


def test_shared_rules_have_one_home_and_are_referenced() -> None:
    d = _descriptions()
    stale = "refused as stale with the current text and gen"
    assert [n for n, t in d.items() if stale in t.lower()] == ["code_edit"]
    for name in ("code_replace", "code_delete"):
        assert "`expect_gen` is optional and works as in code_edit" in d[name]
    notice = "a `notice` field appears only if the disk write failed or is still pending"
    assert [n for n, t in d.items() if notice in t.lower()] == ["code_write_file"]
    assert "The `notice` field works as in code_write_file" in d["code_create"]
