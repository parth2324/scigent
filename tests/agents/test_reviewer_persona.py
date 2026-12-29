"""The bundled ``reviewer`` persona owns both reviewer rubrics (entry gate + completion).

The entry gate assembles its system prompt from ``reviewer.entry.system_prompt.md`` and completion
review reads ``reviewer.exit.system_prompt.md``, both by constructed path — never each other's rubric.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scigent.agents import registry as reg
from scigent.kernel import gates
from scigent.review import completion_cycle as cc

_ROOT = Path(__file__).resolve().parents[2]
_BUNDLED = _ROOT / "scigent" / "agents" / "_bundled"
_ANALYSIS_RUBRIC = _BUNDLED / "prompts" / "reviewer.exit.system_prompt.md"


@pytest.fixture(scope="module")
def registry() -> reg.AgentsRegistry:
    return reg.AgentsRegistry()


def test_reviewer_keeps_the_review_trust_boundary(registry: reg.AgentsRegistry) -> None:
    m = registry.get("reviewer")
    assert m is not None
    assert m.capability_profile == "inert"
    assert m.tool_scope == [] and m.tool_reachable == [] and m.skill_scope == []
    assert (_BUNDLED / "prompts" / "reviewer.exit.system_prompt.md").is_file()


def test_entry_gate_prompt_is_entry_rubric_unchanged(registry: reg.AgentsRegistry) -> None:
    base = (_BUNDLED / "prompts" / "reviewer.entry.system_prompt.md").read_text(encoding="utf-8")
    # The entry gate still reads its rubric by constructed path, and with no armed tool the
    # assembled system prompt is exactly the base rubric.
    home = registry.config.agents_bundled_dir / "prompts" / "reviewer.entry.system_prompt.md"
    assert gates._reviewer_prompt_path(gates._BASE_RUBRIC) == home
    assert gates.build_reviewer_system(None) == base
    # The completion rubric never leaks into the entry gate.
    analysis = _ANALYSIS_RUBRIC.read_text(encoding="utf-8")
    assert analysis not in gates.build_reviewer_system(None)


def test_analyst_completion_review_resolves_to_reviewer_analysis_rubric(registry: reg.AgentsRegistry) -> None:
    analyst = registry.get("analyst")
    assert analyst is not None
    assert analyst.review_gates == ["post_exec"]

    analysis = _ANALYSIS_RUBRIC.read_text(encoding="utf-8")
    system = cc._report_system_prompt()
    assert system == cc._with_completion_calibration(analysis)
    # Never the entry-gate plan rubric, never the generic fallback.
    entry = (_BUNDLED / "prompts" / "reviewer.entry.system_prompt.md").read_text(encoding="utf-8")
    assert entry not in system
    assert cc._SYS_FALLBACK not in system


def test_missing_completion_rubric_falls_back(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(gates, "_reviewer_prompt_path", lambda name: tmp_path / f"{name}.md")
    assert cc._report_system_prompt() == cc._with_completion_calibration(cc._SYS_FALLBACK)
