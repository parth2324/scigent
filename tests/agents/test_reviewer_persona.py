"""The bundled ``reviewer`` persona owns the entry-gate rubric, read by constructed path."""

from __future__ import annotations

from pathlib import Path

import pytest

from scigent.agents import registry as reg
from scigent.kernel import gates

_ROOT = Path(__file__).resolve().parents[2]
_BUNDLED = _ROOT / "scigent" / "agents" / "_bundled"


@pytest.fixture(scope="module")
def registry() -> reg.AgentsRegistry:
    return reg.AgentsRegistry()


def test_reviewer_keeps_the_review_trust_boundary(registry: reg.AgentsRegistry) -> None:
    m = registry.get("reviewer")
    assert m is not None
    assert m.capability_profile == "inert"
    assert m.tool_scope == [] and m.tool_reachable == [] and m.skill_scope == []
    assert (_BUNDLED / "prompts" / "reviewer.entry.system_prompt.md").is_file()


def test_entry_gate_prompt_is_entry_rubric_unchanged(registry: reg.AgentsRegistry) -> None:
    base = (_BUNDLED / "prompts" / "reviewer.entry.system_prompt.md").read_text(encoding="utf-8")
    # The entry gate still reads its rubric by constructed path, and with no armed tool the
    # assembled system prompt is exactly the base rubric.
    home = registry.config.agents_bundled_dir / "prompts" / "reviewer.entry.system_prompt.md"
    assert gates._reviewer_prompt_path(gates._BASE_RUBRIC) == home
    assert gates.build_reviewer_system(None) == base
