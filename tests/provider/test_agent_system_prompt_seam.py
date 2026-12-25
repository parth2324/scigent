"""Plan 0.2 kernel seam: ``ScigentAgent._system_prompt_for_send``.

The agent caches its assembled prompt plus a (static L1-L9, per-session L10) split. The worker
provider's ``compose_system_prompt`` hook (X1 ``WorkerContract``) joins the split; a provider without
the hook gets the assembled prompt unchanged. (Building a full ScigentAgent needs a DB and registries,
so these tests set the cached state directly; the real CLI request shape is covered in
test_provider_cli.py.)
"""

from __future__ import annotations

from scigent.kernel.agent import ScigentAgent, WorkerContract
from scigent.model.providers.claude_code import SYSTEM_PROMPT_DYNAMIC_BOUNDARY, compose_worker_system_prompt

STATIC = "## L1 — Soul (immutable hard rules)\nrules\n\n## L9 — Programmatic-check reminders\nchecks\n"
DYNAMIC = "## L10 — Runtime metadata\nsession_id: S1 · active_agent: scigent_host · role: user · capabilities: none"


def _agent(compose=compose_worker_system_prompt) -> ScigentAgent:
    agent = ScigentAgent.__new__(ScigentAgent)
    agent._worker_contract = WorkerContract(compose_system_prompt=compose)
    agent._cached_system_prompt = f"{STATIC}\n{DYNAMIC}"
    agent._cached_system_prompt_split = (STATIC, DYNAMIC)
    return agent


def test_boundary_hook_puts_l10_behind_the_boundary() -> None:
    text = _agent()._system_prompt_for_send()
    assert text == compose_worker_system_prompt(STATIC, DYNAMIC)
    static, dynamic = text.split(f"\n{SYSTEM_PROMPT_DYNAMIC_BOUNDARY}\n")
    assert static == STATIC and dynamic == DYNAMIC
    # Removing the marker line gives back exactly the assembled prompt (no layer moved or changed).
    assert text.replace(f"\n{SYSTEM_PROMPT_DYNAMIC_BOUNDARY}", "") == f"{STATIC}\n{DYNAMIC}"


def test_provider_without_the_hook_gets_the_prompt_unchanged() -> None:
    assert _agent(compose=None)._system_prompt_for_send() == f"{STATIC}\n{DYNAMIC}"


def test_hook_receives_the_cached_split() -> None:
    seen: list[tuple[str, str]] = []

    def _compose(stable: str, volatile: str) -> str:
        seen.append((stable, volatile))
        return "composed"

    assert _agent(compose=_compose)._system_prompt_for_send() == "composed"
    assert seen == [(STATIC, DYNAMIC)]


def test_stale_split_falls_back_to_the_plain_prompt() -> None:
    agent = _agent()
    agent._cached_system_prompt = "replaced directly"
    assert agent._system_prompt_for_send() == "replaced directly"


def test_invalidate_clears_the_split() -> None:
    agent = _agent()
    agent._invalidate_system_prompt()
    assert agent._cached_system_prompt is None and agent._cached_system_prompt_split is None


def test_compose_without_tail_has_no_marker() -> None:
    assert compose_worker_system_prompt("only static", "") == "only static"
