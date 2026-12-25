"""Refactor guard: legacy host/child prompts are byte-identical across the prompt-seam extraction.

The goldens under ``golden/`` were captured by ``capture_golden.py`` from the PRE-extraction
``ScigentAgent._build_system_prompt`` (wave-1 kernel). The extraction to
``scigent.kernel.prompt_assembly`` must reproduce them byte for byte, including the (static, dynamic)
split that ``_system_prompt_for_send`` puts around the CLI's dynamic-boundary marker.

If an authored asset (soul, persona prompt, skill, tool manifest) legitimately changes, the
asset digest no longer matches and the comparison is skipped with a regenerate instruction; the
structural tests in ``test_prompt_assembly.py`` keep pinning the layer sequence regardless.
"""

from __future__ import annotations

import json

import pytest
from prompt_assembly._harness import GOLDEN_DIR, assets_digest, golden_cases

from scigent.config import ScigentConfig


@pytest.fixture(scope="module")
def config() -> ScigentConfig:
    return ScigentConfig.from_env()


@pytest.fixture(scope="module")
def golden_index(config: ScigentConfig) -> dict:
    meta = json.loads((GOLDEN_DIR / "index.json").read_text(encoding="utf-8"))
    if meta["assets_digest"] != assets_digest(config):
        pytest.skip(
            "authored prompt assets changed since the golden capture; regenerate with "
            "`python tests/prompt_assembly/capture_golden.py` after reviewing the asset diff"
        )
    return meta


@pytest.fixture(scope="module")
def cases(config: ScigentConfig) -> dict:
    return golden_cases(config)


def test_golden_cover_every_case(cases: dict, golden_index: dict) -> None:
    assert sorted(golden_index["cases"]) == sorted(cases)


@pytest.mark.parametrize(
    "case",
    [
        "host",
        "child-analyst",
        "child-analyst-advisory",
        "child-lit_search",
        "child-scout",
        "child-websearch",
        "child-delegate_worker",
        "catalog-analyst",
    ],
)
def test_prompt_is_byte_identical_to_pre_extraction_capture(cases: dict, golden_index: dict, case: str) -> None:
    agent = cases[case]
    agent._invalidate_system_prompt()
    expected = (GOLDEN_DIR / f"{case}.txt").read_bytes().decode("utf-8")
    prompt = agent._build_system_prompt()
    assert prompt == expected
    static, dynamic = agent._cached_system_prompt_split
    assert f"{static}\n{dynamic}" == prompt
    assert dynamic == golden_index["cases"][case]["dynamic"]
    assert len(static) == int(golden_index["cases"][case]["static_len"])
