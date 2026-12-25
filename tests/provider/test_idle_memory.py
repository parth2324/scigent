"""Plan 0.5: idle private memory of a hermetic worker CLI.

The plan's figure is "idle private <= 320 MB", taken from research runs with ``--setting-sources=``
and ``--tools=Read``. The production worker keeps ``setting_sources=["project"]`` and the persona's
builtins. On the reference host (Win11 ARM64, CLI 2.1.337) it measured 326-331 MB hermetic vs
~362 MB without the hermetic env, so the bound here is 345 MB: it catches a regression to the
non-hermetic footprint without flaking on the ~10 MB run-to-run noise.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import psutil

import scigent.model.providers.claude_code as cc

IDLE_PRIVATE_MB_MAX = 345


def _private_mb(proc: psutil.Process) -> float:
    info = proc.memory_info()
    private = getattr(info, "private", None)  # Windows: private bytes (commit charge)
    if private is None:
        private = proc.memory_full_info().uss
    return private / (1024 * 1024)


def test_idle_hermetic_worker_private_memory(provider_env: Path, tmp_path: Path) -> None:
    from claude_agent_sdk import ClaudeSDKClient

    from scigent.agents.capability_policy import resolve_capability

    opts = cc._build_worker_options(
        system_text="IDLE prompt",
        workdir=str(tmp_path / "wd"),
        max_turns=2,
        model="claude-haiku-4-5",
        effort="low",
        capability=resolve_capability(None, policy="inspector"),
    )

    async def run() -> float:
        async with ClaudeSDKClient(options=opts) as client:
            await client.query("hi")
            async for _ in client.receive_response():
                pass
            await asyncio.sleep(3.0)  # settle: idle after one turn
            me = psutil.Process()
            procs = [p for p in me.children(recursive=True) if "claude" in (p.name() or "").lower()]
            assert procs, "no CLI child found"
            return max(_private_mb(p) for p in procs)

    mb = asyncio.run(run())
    print(f"idle hermetic worker private: {mb:.0f} MB")
    assert mb <= IDLE_PRIVATE_MB_MAX


