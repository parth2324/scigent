"""Prompt-assembly test harness: DB-free ``ScigentAgent`` shells for the prompt path (workstream E).

The suite has no Postgres, so a real ``ScigentAgent(...)`` cannot be constructed. The system-prompt
path reads a small, fixed attribute set off ``self``; :func:`make_prompt_agent` builds an instance via
``ScigentAgent.__new__`` and sets exactly that set, with the SAME derivations ``__init__`` and
``spawn._run_one_brief`` use (bounded persona manifest, persona tool resolution, role/persona tool
narrowing, ``SkillScope``). Every other input is a fixed sentinel so captures are deterministic.

Used by the golden refactor guard (``test_golden_prompts.py``), the A15 structural test, and the
capture script (``capture_golden.py``) that produced the golden files from the PRE-extraction kernel.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

#: The fixed L4 block the fake state DB renders (L4 is a DB read in production).
FAKE_USER_MD = "- **units:** report effect sizes with 95% CIs (pref, fake)"
FAKE_SESSION_ID = "00000000-0000-4000-8000-00000000c0de"
FAKE_PARENT_SESSION_ID = "00000000-0000-4000-8000-0000000000a1"

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"


class _FakeStateDB:
    def render_user_md_block(self, *, user_id: int | None) -> str:
        return FAKE_USER_MD if user_id else ""


def fake_snapshot(persona: str) -> Any:
    from scigent.memory.snapshot import MemorySnapshot

    return MemorySnapshot(
        reference_cards=f"(fake reference cards for {persona})",
        project_memory="- [p1] fake project memory line (pinned)",
        findings_digest="- fake finding: gene X is up",
    )


def _tool(name: str) -> Any:
    """A name-only tool stand-in: only tool NAMES reach the prompt (L7 exclusion set, L7b gate)."""
    return SimpleNamespace(name=name)


#: The host's delegation-capable tool surface (names only; L7b renders iff delegate_task is present).
HOST_TOOL_NAMES = ("delegate_task", "delegate_parallel", "get_delegation_result", "run_python")


def make_prompt_agent(
    *,
    config: Any,
    active_agent_id: str,
    manifest: Any,
    tool_names: tuple[str, ...] | list[str],
    system_prompt_extras: str = "",
    session_id: str = FAKE_SESSION_ID,
    user_id_int: int | None = 1,
) -> Any:
    """An attribute-complete prompt-path shell of ``ScigentAgent`` (no DB, no session row)."""
    from scigent.kernel.agent import ScigentAgent
    from scigent.profile.role import resolve_access_context
    from scigent.skills.scope import SkillScope, UnscopedPolicy

    agent = ScigentAgent.__new__(ScigentAgent)
    access = resolve_access_context(config)
    agent.config = config
    agent.state_db = _FakeStateDB()
    agent.profile = SimpleNamespace(user_id="local", project_id="default", user_id_int=user_id_int)
    agent.active_agent_id = active_agent_id
    agent._agent_manifest = manifest
    agent._access = access
    agent._role = access.role
    agent.tools = [_tool(n) for n in tool_names]
    agent._tools_by_name = {t.name: t for t in agent.tools}
    agent._skill_scope = SkillScope(access=access, manifest=manifest, unscoped=UnscopedPolicy.DENY)
    agent._skill_embed = tuple(manifest.skill_embed if manifest is not None else ())
    agent._embedded_skill_names = frozenset(agent._skill_embed)
    agent._system_prompt_extras = system_prompt_extras
    agent._memory_snapshot = fake_snapshot(manifest.name if manifest is not None else active_agent_id)
    agent.session_id = session_id
    agent.parent_session_id = None
    agent._cached_system_prompt = None
    agent._cached_system_prompt_split = None
    agent._turn_context_window_tokens = config.context_window_tokens
    agent._tools_schema_tokens = 0
    # The shipped worker provider's prompt-composition hook (X1 WorkerContract).
    from scigent.kernel.agent import WorkerContract
    from scigent.model.providers.claude_code import compose_worker_system_prompt

    agent._worker_contract = WorkerContract(owns_tool_loop=True, compose_system_prompt=compose_worker_system_prompt)
    return agent


def legacy_child_brief(parent_session_id: str, advisory: str | None) -> str:
    """Frozen copy of the PRE-wave-2 inline brief in ``spawn._run_one_brief`` (test oracle only).

    Used to prove ``agent_defs.compose_child_brief`` is byte-identical to the inline text until
    workstream D switches ``spawn.py`` to call it.
    """
    child_brief = (
        f"You are a delegated worker spawned by parent session {parent_session_id}. "
        f"Your sole task is below. "
        f"Be concise — return a structured result "
        f"with key findings, numbers, and any artifact paths. Don't ask clarifying "
        f"questions; do your best with the brief as given."
    )
    if advisory:
        child_brief = f"{child_brief}\n\n{advisory}"
    return child_brief


def make_child_agent(
    config: Any,
    persona: str,
    *,
    parent_session_id: str = FAKE_PARENT_SESSION_ID,
    advisory: str | None = None,
) -> Any:
    """A legacy delegated child as ``_run_one_brief`` builds it (``persona=""`` = ad-hoc worker).

    Same manifest derivation as ``_resolve_child_scope`` (bounded persona manifest / ad-hoc synthetic
    manifest). Tool availability is deployment-dependent (credentials, optional imports), so the
    tool list is empty and the availability ``advisory`` is explicit — neither changes any layer
    except the advisory paragraph of L8, which is passed in.
    """
    from scigent.agents.registry import get_agents_registry
    from scigent.delegation.spawn import _adhoc_child_manifest, _bounded_persona_manifest

    if persona:
        manifest = _bounded_persona_manifest(get_agents_registry().get(persona))
        agent_id = persona
    else:
        manifest = _adhoc_child_manifest([])
        agent_id = "delegate_worker"
    return make_prompt_agent(
        config=config,
        active_agent_id=agent_id,
        manifest=manifest,
        tool_names=(),
        system_prompt_extras=legacy_child_brief(parent_session_id, advisory),
    )


def make_host_agent(config: Any) -> Any:
    from scigent.agents.registry import get_agents_registry

    return make_prompt_agent(
        config=config,
        active_agent_id="scigent_host",
        manifest=get_agents_registry().get("scigent_host"),
        tool_names=HOST_TOOL_NAMES,
    )


def golden_cases(config: Any) -> dict[str, Any]:
    """name → prompt-path agent shell, for every bundled persona as host-shaped AND every child shape."""
    from scigent.agents.registry import get_agents_registry

    reg = get_agents_registry()
    cases: dict[str, Any] = {"host": make_host_agent(config)}
    for m in reg.delegatable_specialists():
        cases[f"child-{m.name}"] = make_child_agent(config, m.name)
    cases["child-delegate_worker"] = make_child_agent(config, "")
    # A scoped persona with a non-"none" tool catalog exercises the L7 block (no bundled one does).
    analyst = reg.get("analyst")
    cases["catalog-analyst"] = make_prompt_agent(
        config=config,
        active_agent_id="analyst",
        manifest=analyst.model_copy(update={"tool_catalog": "categories"}),
        tool_names=("run_python",),
    )
    cases["child-analyst-advisory"] = make_child_agent(config, "analyst", advisory="(fake availability advisory)")
    return cases


def assembly_input_files(config: Any) -> list[Path]:
    """Every authored file the golden prompts read (for the asset-drift guard)."""
    root = Path(__file__).resolve().parents[2] / "scigent"
    files = [Path(config.soul_md_path)]
    files += sorted((root / "prompts").glob("*.md"))
    files += sorted((root / "agents" / "_bundled").rglob("*.yaml"))
    files += sorted((root / "agents" / "_bundled" / "prompts").glob("*.md"))
    files += sorted((root / "skills").rglob("*.md"))
    files += sorted((root / "tools").rglob("*.yaml"))
    return [f for f in files if f.is_file()]


def assets_digest(config: Any) -> str:
    import hashlib

    h = hashlib.sha256()
    root = Path(__file__).resolve().parents[2]
    for f in assembly_input_files(config):
        try:
            rel = f.resolve().relative_to(root).as_posix()
        except ValueError:
            rel = f.name
        h.update(rel.encode())
        h.update(b"\0")
        h.update(f.read_bytes().replace(b"\r\n", b"\n"))
        h.update(b"\0")
    # Deployment-dependent registry state that reaches the prompt (L7 catalog, L10 capability status).
    from scigent.agents.registry import get_agents_registry
    from scigent.discovery_metadata import render_capability_status
    from scigent.tools.registry import get_tools_registry

    tool_manifests = get_tools_registry(config).list_all()
    h.update("\n".join(sorted(m.name for m in tool_manifests)).encode())
    h.update(render_capability_status(get_agents_registry(config).list_all(), tool_manifests).encode())
    return h.hexdigest()
