"""I10 / owner decision Q16: the hidden ``analyze_code`` tool and its gated ``code_analysis`` skill are
retired (``code_open`` covers outlines). The exposure denylist machinery stays, now empty."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from scigent.profile.role import AccessContext
from scigent.skills import exposure
from scigent.tool_cache import authority

_PKG = Path(__file__).resolve().parents[2] / "scigent"
_RETIRED = re.compile(r"analyze_code|code_analysis")


def test_bundled_tool_skill_and_impl_are_gone() -> None:
    assert not (_PKG / "tools" / "_bundled" / "analyze_code.yaml").exists()
    assert not (_PKG / "skills" / "_bundled" / "code_analysis.md").exists()
    assert importlib.util.find_spec("scigent.bio_tools.code.analyzer") is None


def test_no_remaining_references_in_the_package() -> None:
    hits = []
    for path in _PKG.rglob("*"):
        if path.suffix not in {".py", ".yaml", ".yml", ".md", ".json", ".txt"} or "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if _RETIRED.search(text):
            hits.append(str(path.relative_to(_PKG)))
    assert hits == []


def test_cli_has_no_analyze_command() -> None:
    from scigent import cli

    names = {cmd.name or cmd.callback.__name__ for cmd in cli.app.registered_commands}
    assert "analyze" not in names


def test_exposure_sets_are_empty_but_the_filter_still_works(monkeypatch: pytest.MonkeyPatch) -> None:
    assert exposure.DEVELOPER_ONLY_TOOLS == frozenset()
    assert exposure.DEVELOPER_ONLY_SKILLS == frozenset()
    ctx = AccessContext(role="user")
    specs = [SimpleNamespace(name="a"), SimpleNamespace(name="b")]
    assert exposure.visible_tool_specs(specs, ctx=ctx) == specs  # type: ignore[arg-type]
    monkeypatch.setattr(exposure, "DEVELOPER_ONLY_TOOLS", frozenset({"b"}))
    assert [s.name for s in exposure.visible_tool_specs(specs, ctx=ctx)] == ["a"]  # type: ignore[arg-type]
    skills = [SimpleNamespace(name="x", slash="xs"), SimpleNamespace(name="y", slash="ys")]
    monkeypatch.setattr(exposure, "DEVELOPER_ONLY_SKILLS", frozenset({"ys"}))
    assert [s.name for s in exposure.visible_skills(skills, ctx=ctx)] == ["x"]  # type: ignore[arg-type]


def test_cache_authority_digest_tracks_the_sets(monkeypatch: pytest.MonkeyPatch) -> None:
    empty = authority.exposure_policy_digest()
    monkeypatch.setattr(exposure, "DEVELOPER_ONLY_TOOLS", frozenset({"something"}))
    assert authority.exposure_policy_digest() != empty
