"""Structural tests for the fan-out prompt assets (CLAUDE.md: one authored home, composed at a named
seam, no allowlist rows).

* every asset exists, has its sections, and is loaded ONLY by ``fanout_prompts.py``;
* zero copies of any asset sentence anywhere else in the source tree (scigent/);
* the tag spelling agrees with the bridge's ``BRIEF_TAG_RE``;
* the delegation stub starts with ``sessions.fork.STUB_MARKER`` (whose spelling stays in fork.py);
* renderers are byte-stable and every placeholder is filled.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from scigent.delegation import fanout_prompts as fp
from scigent.delegation.fanout_bridge import BRIEF_TAG_RE
from scigent.sessions.fork import STUB_MARKER

ROOT = Path(fp.__file__).resolve().parents[2]
ASSETS = (
    fp.COORDINATOR_PROMPT_FILE,
    fp.DELEGATION_STUB_FILE,
    fp.DISPATCH_PROMPT_FILE,
    fp.HOST_SINGLE_DISPATCH_FILE,
    fp.RELAY_PROMPT_FILE,
)
SECTIONS = {
    fp.COORDINATOR_PROMPT_FILE: {"fresh_preamble", "fork_preamble", "instructions", "row", "start"},
    fp.DELEGATION_STUB_FILE: {"stub"},
    fp.DISPATCH_PROMPT_FILE: {"dispatch", "reask"},
    fp.HOST_SINGLE_DISPATCH_FILE: {"directive"},
    fp.RELAY_PROMPT_FILE: {"relay"},
}
ROWS = [fp.CoordinatorBriefRow("b0", "scigent-a-b0", "first"), fp.CoordinatorBriefRow("b1", "scigent-b-b1", 'say "hi"')]


def _source_files() -> list[Path]:
    out = [p for p in (ROOT / "scigent").rglob("*") if p.is_file() and p.suffix in {".py", ".md", ".txt", ".json"}]
    return [p for p in out if "__pycache__" not in p.parts]


def _sentences(text: str) -> list[str]:
    body = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    body = re.sub(r"\{\{[a-z_]+\}\}", "\x00", body)
    parts = re.split(r"(?<=[.:;])\s+|\n+|\x00", body)
    return [" ".join(p.split()) for p in parts if len(" ".join(p.split())) >= 30]


@pytest.mark.parametrize("asset", ASSETS, ids=lambda p: p.name)
def test_asset_exists_with_its_sections(asset: Path) -> None:
    assert set(fp.load_fanout_sections(asset)) == SECTIONS[asset]
    assert fp.load_fanout_asset(asset)


def test_missing_asset_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        fp.load_fanout_asset(tmp_path / "nope.md")


def test_assets_are_loaded_only_by_fanout_prompts() -> None:
    names = [a.name for a in ASSETS]
    for path in _source_files():
        if path.suffix != ".py" or path == Path(fp.__file__).resolve():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for name in names:
            assert name not in text, f"{path} references {name}: load it through fanout_prompts only"


def test_zero_duplicates_of_any_asset_sentence() -> None:
    asset_paths = {a.resolve() for a in ASSETS}
    sentences = {s: a.name for a in ASSETS for s in _sentences(a.read_text(encoding="utf-8"))}
    assert len(sentences) >= 10
    offenders = []
    for path in _source_files():
        if path.resolve() in asset_paths:
            continue
        flat = " ".join(path.read_text(encoding="utf-8", errors="replace").split())
        offenders += [(str(path), s) for s in sentences if s in flat]
    assert offenders == []


def test_brief_tag_agrees_with_the_bridge() -> None:
    for brief in ("b0", "abc-1.2:x", "Z_9"):
        tag = fp.brief_tag(brief)
        assert BRIEF_TAG_RE.findall(f"please {tag} now") == [brief]
    rendered = fp.render_coordinator_system_prompt(ROWS, mode="fresh")
    assert BRIEF_TAG_RE.findall(rendered) == ["b0", "b1"]


def test_delegation_stub_starts_with_the_fork_marker_and_names_the_role() -> None:
    stub = fp.render_delegation_stub(host_session_id="host-1", fanout_id="fo-9", brief_ids=["b0", "b1"])
    assert stub.startswith(STUB_MARKER + " ")
    assert "delegation coordinator" in stub and "fo-9" in stub and "host-1" in stub and "b0, b1" in stub
    assert STUB_MARKER not in fp.DELEGATION_STUB_FILE.read_text(encoding="utf-8")


def test_renderers_fill_every_placeholder_and_are_stable() -> None:
    outs = [
        fp.render_coordinator_system_prompt(ROWS, mode="fresh"),
        fp.render_coordinator_system_prompt(ROWS, mode="fork"),
        fp.render_coordinator_start_query(),
        fp.render_dispatch_query(ROWS),
        fp.render_reask_query(ROWS[:1]),
        fp.render_host_single_directive(brief_id="b7", subagent_type="scigent-x"),
        fp.render_delegation_stub(host_session_id="h", fanout_id="f", brief_ids=["b0"]),
        fp.render_relay_request(agent_id="a9", message="keep {{this}} as typed"),
    ]
    assert all("{{" not in o and "}}" not in o for o in outs[:-1])
    assert 'to="a9"' in outs[7] and outs[7].endswith("keep {{this}} as typed")
    assert outs[0] == fp.render_coordinator_system_prompt(ROWS, mode="fresh")
    assert outs[0] != outs[1] and outs[0].split("\n\n", 1)[1] == outs[1].split("\n\n", 1)[1]
    assert "Issue exactly 2 Agent" in outs[0] and "description=\"say 'hi'\"" in outs[0]
    assert 'prompt="BRIEF:b7"' in outs[5] and "scigent-x" in outs[5]
    with pytest.raises(ValueError):
        fp.render_coordinator_system_prompt([], mode="fresh")
