"""Regenerate the golden legacy prompts (workstream E refactor guard).

Run from the repo root:  ``python tests/prompt_assembly/capture_golden.py``

The checked-in goldens were captured from the PRE-extraction ``ScigentAgent._build_system_prompt``
(wave-1 kernel). Regenerate only when an authored prompt asset legitimately changed (the golden test
then reports an asset-digest mismatch instead of a byte diff); never to paper over an assembly diff.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def main() -> None:
    from prompt_assembly._harness import GOLDEN_DIR, assets_digest, golden_cases

    from scigent.config import ScigentConfig

    config = ScigentConfig.from_env()
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    index: dict[str, dict[str, str]] = {}
    for name, agent in golden_cases(config).items():
        prompt = agent._build_system_prompt()
        static, dynamic = agent._cached_system_prompt_split
        (GOLDEN_DIR / f"{name}.txt").write_bytes(prompt.encode("utf-8"))
        index[name] = {"static_len": str(len(static)), "dynamic": dynamic}
    meta = {"assets_digest": assets_digest(config), "cases": index}
    (GOLDEN_DIR / "index.json").write_bytes((json.dumps(meta, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    print(f"wrote {len(index)} golden prompts to {GOLDEN_DIR}")


if __name__ == "__main__":
    main()
