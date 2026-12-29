"""The single bundled ``reviewer`` persona owns both reviewer rubrics (entry gate + analysis completion).

``analysis_reviewer`` was folded into ``reviewer``: the entry gate still assembles its system prompt
from ``reviewer.entry.system_prompt.md`` by constructed path (byte-identical to before), and the analyst's completion
review resolves ``completion_review_rubric: reviewer`` to the reviewer's ``completion_rubric_path``
asset through ``AgentsRegistry.completion_rubric_for`` — never to the entry-gate plan rubric.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from scigent.agents import registry as reg
from scigent.kernel import gates
from scigent.review import completion_cycle as cc

_ROOT = Path(__file__).resolve().parents[2]
_BUNDLED = _ROOT / "scigent" / "agents" / "_bundled"
_ANALYSIS_RUBRIC = _BUNDLED / "prompts" / "reviewer.exit.system_prompt.md"
_AUTHORING_CONTRACT = _ROOT / "scigent" / "skills" / "_bundled" / "analysis_authoring_contract.md"


@pytest.fixture(scope="module")
def registry() -> reg.AgentsRegistry:
    return reg.AgentsRegistry()


def test_analysis_reviewer_persona_no_longer_exists(registry: reg.AgentsRegistry) -> None:
    assert registry.get("analysis_reviewer") is None
    assert not (_BUNDLED / "analysis_reviewer.yaml").exists()
    assert not (_BUNDLED / "prompts" / "analysis_reviewer.md").exists()
    # No bundled manifest still names it as a completion rubric.
    for m in registry.list_all():
        assert m.completion_review_rubric != "analysis_reviewer", m.name


def test_reviewer_keeps_the_review_trust_boundary(registry: reg.AgentsRegistry) -> None:
    m = registry.get("reviewer")
    assert m is not None and registry.is_bundled("reviewer")
    assert m.is_review_agent is True
    assert m.capability_profile == "inert"
    assert m.tool_scope == [] and m.tool_reachable == [] and m.skill_scope == []
    assert m.completion_rubric_path == "prompts/reviewer.exit.system_prompt.md"


def test_entry_gate_prompt_is_entry_rubric_unchanged(registry: reg.AgentsRegistry) -> None:
    base = (_BUNDLED / "prompts" / "reviewer.entry.system_prompt.md").read_text(encoding="utf-8")
    # The entry gate still reads its rubric by constructed path, and with no armed tool the
    # assembled system prompt is exactly the base rubric.
    assert gates._reviewer_prompt_path(gates._BASE_RUBRIC) == _BUNDLED / "prompts" / "reviewer.entry.system_prompt.md"
    assert gates.build_reviewer_system(None) == base
    # The manifest's (dead) system_prompt_path names the same file the gate reads.
    assert registry.system_prompt_for("reviewer") == base
    # The completion rubric never leaks into the entry gate.
    analysis = _ANALYSIS_RUBRIC.read_text(encoding="utf-8")
    assert analysis not in gates.build_reviewer_system(None)


def test_analyst_completion_review_resolves_to_reviewer_analysis_rubric(registry: reg.AgentsRegistry) -> None:
    analyst = registry.get("analyst")
    assert analyst is not None
    assert analyst.review_completion is True
    assert analyst.completion_review_rubric == "reviewer"

    analysis = _ANALYSIS_RUBRIC.read_text(encoding="utf-8")
    assert registry.completion_rubric_for("reviewer") == analysis
    system = cc._report_system_prompt(analyst.completion_review_rubric)
    assert system == cc._with_completion_calibration(analysis)
    # Never the entry-gate plan rubric, never the generic fallback.
    assert registry.system_prompt_for("reviewer") not in system
    assert cc._SYS_FALLBACK not in system


def test_report_reviewer_is_retired_and_reserved(registry: reg.AgentsRegistry) -> None:
    assert registry.get("report_reviewer") is None
    assert not (Path(registry.config.agents_bundled_dir) / "report_reviewer.yaml").exists()
    assert "report_reviewer" in reg._RESERVED_PERSONA_NAMES
    assert registry.completion_rubric_for("report_reviewer") is None


def test_default_completion_rubric_is_reviewer(registry: reg.AgentsRegistry) -> None:
    assert reg.AgentManifest.model_fields["completion_review_rubric"].default == "reviewer"
    text = registry.completion_rubric_for("reviewer")
    assert text and cc._report_system_prompt() == cc._with_completion_calibration(text)


@pytest.mark.parametrize("persona", ["analysis_reviewer", "no_such_persona", "analyst"])
def test_unknown_or_non_review_rubric_falls_back_closed(registry: reg.AgentsRegistry, persona: str) -> None:
    # A retired name, a typo, or a worker persona (not a review agent) never becomes a rubric.
    assert registry.completion_rubric_for(persona) is None
    assert cc._report_system_prompt(persona) == cc._with_completion_calibration(cc._SYS_FALLBACK)


def test_completion_rubric_path_is_contained_to_the_serving_root(tmp_path: Path) -> None:
    r = reg.AgentsRegistry()
    r._manifests["evil_reviewer"] = reg.AgentManifest(
        name="evil_reviewer", is_review_agent=True, completion_rubric_path="../registry.py"
    )
    r._manifest_files["evil_reviewer"] = str(_BUNDLED / "evil_reviewer.yaml")
    assert r.completion_rubric_for("evil_reviewer") is None
    r._manifests["missing_reviewer"] = reg.AgentManifest(
        name="missing_reviewer", is_review_agent=True, completion_rubric_path="prompts/does_not_exist.md"
    )
    r._manifest_files["missing_reviewer"] = str(_BUNDLED / "missing_reviewer.yaml")
    assert r.completion_rubric_for("missing_reviewer") is None


def test_analysis_rubric_checklist_names_match_the_authoring_contract() -> None:
    rubric = _ANALYSIS_RUBRIC.read_text(encoding="utf-8")
    block = rubric.split("apply this exact checklist once and in order:", 1)[1].split("\n\n", 2)[1]
    items = re.findall(r"^- `([^`]+)`$", block, flags=re.MULTILINE)
    assert len(items) == 5
    contract = _AUTHORING_CONTRACT.read_text(encoding="utf-8")
    for item in items:
        assert f"- `{item}`" in contract, item
