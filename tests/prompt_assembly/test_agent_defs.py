"""A15 and the agent-definition compiler (``scigent.delegation.agent_defs``, workstream E).

A15: for every delegatable persona and the ad-hoc ``delegated_worker``:
* per-brief — ``build_agent_definition(..., brief=BriefContext(prompt_inputs=prompt_inputs_from_agent(child)))
  .prompt == child._build_system_prompt()`` byte for byte;
* per-persona (Q-11) — the definition prompt equals the legacy child's static layers, with ``L10``
  the ONE documented varying layer, and ``render_child_runtime_block`` reproduces that L10 exactly.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from prompt_assembly._harness import (
    FAKE_PARENT_SESSION_ID,
    _FakeStateDB,
    fake_snapshot,
    legacy_child_brief,
    make_child_agent,
)

from scigent.config import ScigentConfig
from scigent.delegation import agent_defs
from scigent.kernel import prompt_assembly as pa

_ROOT = Path(__file__).resolve().parents[2]
#: The documented varying layer between a per-persona definition and the legacy child prompt.
VARYING_LAYERS = ("L10",)

#: Per-SEND overlays a legacy child's FIRST worker send carries beyond the system prompt, which a
#: fan-out / in-host child's dispatched brief does NOT (documented omission, not a parity gap in the
#: system prompt): the kernel's query-relevant ``<memory-context>`` prefetch overlay
#: (``ScigentAgent._API_TEXT_OVERLAYS``, rendered per send by ``_compose_api_messages``). The child's
#: memory layers L6/L7 (findings digest, project memory) are in its system prompt either way.
VARYING_SEND_OVERLAYS = ("memory-context",)


class _FakeHostDB(_FakeStateDB):
    def get_session_identity(self, session_id: str) -> dict[str, str] | None:
        return {"user_id": "local", "project_id": "default"} if session_id == FAKE_PARENT_SESSION_ID else None


@pytest.fixture(scope="module")
def config() -> ScigentConfig:
    return ScigentConfig.from_env()


@pytest.fixture
def patched_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    import scigent.memory.snapshot as snapshot_mod

    monkeypatch.setattr(snapshot_mod, "build_snapshot", lambda *, persona, **_: fake_snapshot(persona))


def _personas() -> list[str]:
    from scigent.agents.registry import get_agents_registry

    return [m.name for m in get_agents_registry().delegatable_specialists()] + [""]


def _manifest(persona: str) -> Any:
    from scigent.agents.registry import get_agents_registry

    return get_agents_registry().get(persona) if persona else None


@pytest.mark.parametrize("persona", _personas())
def test_a15_per_brief_prompt_equals_legacy_child(config: ScigentConfig, persona: str) -> None:
    child = make_child_agent(config, persona)
    legacy = child._build_system_prompt()
    brief = agent_defs.BriefContext(
        brief_id="b1",
        child_session_id=child.session_id,
        prompt_inputs=agent_defs.prompt_inputs_from_agent(child),
        max_turns=30,
    )
    spec = agent_defs.build_agent_definition(
        _manifest(persona),
        brief=brief,
        config=config,
        tools=agent_defs.persona_builtin_tools(_manifest(persona), config=config),
    )
    assert spec.prompt == legacy
    assert spec.name == agent_defs.agent_type_name(persona, "b1")
    assert spec.max_turns == 30
    assert spec.permission_mode == "default"


@pytest.mark.parametrize("persona", _personas())
def test_a15_per_persona_prompt_equals_legacy_static_layers(
    config: ScigentConfig, patched_snapshot: None, persona: str
) -> None:
    from scigent.profile.role import resolve_access_context

    child = make_child_agent(config, persona)
    child._build_system_prompt()
    legacy_static, legacy_dynamic = child._cached_system_prompt_split
    inputs = agent_defs.prompt_inputs_for_persona(
        _manifest(persona),
        config=config,
        host_session_id=FAKE_PARENT_SESSION_ID,
        user_id_int=1,
        project_id=None,
        state_db=_FakeHostDB(),
        access=resolve_access_context(config),
        tool_names=(),
        advisory=None,
    )
    spec = agent_defs.build_agent_definition(
        _manifest(persona),
        brief=None,
        config=config,
        tools=agent_defs.persona_builtin_tools(_manifest(persona), config=config),
        prompt=pa.compose_system_prompt(inputs),
    )
    assert spec.prompt == legacy_static
    assert VARYING_LAYERS == ("L10",) and "## L10" not in spec.prompt
    # The varying layer travels in the dispatched prompt, rendered by the SAME L10 renderer.
    block = agent_defs.render_child_runtime_block(child_session_id=child.session_id, persona=persona, config=config)
    assert block == legacy_dynamic
    assert f"{spec.prompt}\n{block}" == child._build_system_prompt()


def test_compose_child_brief_is_byte_identical_to_legacy_inline_text() -> None:
    for advisory in (None, "", "Note: tool X unavailable here."):
        assert agent_defs.compose_child_brief("sid-123", advisory=advisory) == legacy_child_brief("sid-123", advisory)


def test_child_brief_prefix_has_one_home() -> None:
    """The prefix text is authored only in ``prompts/child_brief_prefix.md``.

    Interim duplicate (CLAUDE.md rule, recorded in the wave-2 E change description): the inline
    copy in ``spawn._run_one_brief`` stays until workstream D switches it to ``compose_child_brief``.
    This set may only shrink.
    """
    interim = {"scigent/delegation/spawn.py"}
    needle = "Be concise — return a structured result"
    hits = {
        p.relative_to(_ROOT).as_posix()
        for p in (_ROOT / "scigent").rglob("*")
        if p.is_file() and p.suffix in {".py", ".md", ".yaml", ".txt"} and needle in p.read_text(encoding="utf-8")
    }
    assert "scigent/delegation/prompts/child_brief_prefix.md" in hits
    assert hits - {"scigent/delegation/prompts/child_brief_prefix.md"} <= interim


def test_agent_type_name_is_sanitized_and_capped() -> None:
    assert agent_defs.agent_type_name("analyst") == "scigent-analyst"
    assert agent_defs.agent_type_name("") == "scigent-delegated_worker"
    assert agent_defs.agent_type_name("librarian", "B 7/x") == "scigent-librarian-b-7-x"
    long = agent_defs.agent_type_name("analyst", "x" * 200)
    assert len(long) <= 64 and long == agent_defs.agent_type_name("analyst", "x" * 200)
    assert long != agent_defs.agent_type_name("analyst", "x" * 199)
    import re

    assert re.fullmatch(r"[a-z0-9_-]+", long)


def test_mcp_prefix_matches_the_server_name() -> None:
    from scigent.bio_tools.mcp_server import SERVER_NAME

    assert agent_defs.MCP_TOOL_PREFIX == f"mcp__{SERVER_NAME}__"


@pytest.mark.parametrize("persona", _personas())
def test_persona_builtin_tools_match_the_legacy_worker_options(config: ScigentConfig, persona: str) -> None:
    """Same derivation as ``claude_code._build_worker_options``'s ``tools`` for the child capability."""
    from scigent.agents.capability_policy import resolve_capability
    from scigent.delegation.spawn import _adhoc_child_manifest, _bounded_persona_manifest

    manifest = _manifest(persona)
    child_manifest = _bounded_persona_manifest(manifest) if manifest is not None else _adhoc_child_manifest([])
    expected = tuple(sorted(resolve_capability(child_manifest).builtins))
    got = agent_defs.persona_builtin_tools(manifest, config=config)
    assert got == expected
    assert "Agent" not in got


@pytest.mark.parametrize(
    "bad", ["Agent", "SendMessage", "mcp__scigent_tools__delegate_task", "mcp__scigent_tools__delegate_parallel"]
)
def test_definition_refuses_forbidden_tools(config: ScigentConfig, bad: str) -> None:
    prompt = pa.compose_system_prompt(
        pa.PromptLayerInputs(*(["x"] * 2), (), *(["x"] * 11))  # type: ignore[arg-type]
    )
    with pytest.raises(ValueError):
        agent_defs.build_agent_definition(None, brief=None, config=config, tools=["Read", bad], prompt=prompt)


def test_spec_shape_digest_and_sdk_round_trip(config: ScigentConfig) -> None:
    from claude_agent_sdk import AgentDefinition

    from scigent.agents.registry import get_agents_registry

    analyst = get_agents_registry().get("analyst")
    tools = agent_defs.definition_tool_names(builtins=("Read", "Bash"), scigent_tool_names=("run_python",), meta=True)
    assert tools[:2] == ("Bash", "Read")
    assert "mcp__scigent_tools__run_python" in tools and "mcp__scigent_tools__find_tools" in tools

    def spec_for(body: str) -> agent_defs.AgentDefinitionSpec:
        prompt = pa.ComposedSystemPrompt(static=body, dynamic="## L10 — Runtime metadata\nx")
        return agent_defs.build_agent_definition(analyst, brief=None, config=config, tools=tools, prompt=prompt)

    a, b = spec_for("body one"), spec_for("body two")
    assert a.prompt == "body one"
    assert a.structural_digest == b.structural_digest  # prompt bodies never recycle the host (§6.3)
    assert a.mcp_servers == ("scigent_tools",)
    assert a.model == analyst.model and a.max_turns == config.max_delegate_iterations
    sdk = a.to_sdk()
    assert isinstance(sdk, AgentDefinition)
    assert (sdk.prompt, sdk.tools, sdk.model, sdk.maxTurns, sdk.permissionMode, sdk.mcpServers) == (
        "body one",
        list(tools),
        analyst.model,
        config.max_delegate_iterations,
        "default",
        ["scigent_tools"],
    )


def test_adhoc_definition_inherits_the_worker_model(config: ScigentConfig) -> None:
    prompt = pa.ComposedSystemPrompt(static="s", dynamic="d")
    spec = agent_defs.build_agent_definition(None, brief=None, config=config, tools=("Read",), prompt=prompt)
    assert spec.model is None  # ad-hoc manifest model="" → the worker default (as _run_one_brief)
    assert spec.name == "scigent-delegated_worker"


def test_max_turns_clamp(config: ScigentConfig) -> None:
    inputs = make_child_agent(config, "analyst").prompt_layer_inputs()
    for requested, expected in ((1, 8), (50, 50), (10_000, config.max_delegate_iterations)):
        brief = agent_defs.BriefContext(brief_id="b", child_session_id="c", prompt_inputs=inputs, max_turns=requested)
        spec = agent_defs.build_agent_definition(None, brief=brief, config=config, tools=("Read",))
        assert spec.max_turns == expected


def test_host_agent_definitions_one_per_visible_specialist_plus_worker(
    config: ScigentConfig, patched_snapshot: None
) -> None:
    from scigent.agents.registry import get_agents_registry
    from scigent.profile.role import resolve_access_context
    from scigent.skills.exposure import visible_agents

    access = resolve_access_context(config)
    defs = agent_defs.host_agent_definitions(
        config=config,
        host_session_id=FAKE_PARENT_SESSION_ID,
        user_id_int=1,
        project_id="default",
        access=access,
        state_db=_FakeHostDB(),
    )
    visible = {m.name for m in visible_agents(get_agents_registry().delegatable_specialists(), ctx=access)}
    names = {spec.extra["persona"] for spec in defs.values()}
    assert "delegated_worker" in names
    assert names - {"delegated_worker"} <= visible  # a persona the legacy rail would refuse is skipped
    for name, spec in defs.items():
        assert (
            name
            == spec.name
            == agent_defs.agent_type_name("" if spec.extra["persona"] == "delegated_worker" else spec.extra["persona"])
        )
        assert "## L10" not in spec.prompt and spec.prompt.startswith("## L1 — Soul")
        assert "Agent" not in spec.tools
        assert not any(t.endswith(("__delegate_task", "__delegate_parallel")) for t in spec.tools)


def test_varying_send_overlays_name_real_kernel_overlays() -> None:
    """The documented fan-out omission names an overlay the kernel actually has (so it cannot go
    stale silently if the overlay is renamed or removed)."""
    import inspect

    from scigent.kernel import agent

    src = inspect.getsource(agent)
    for overlay in VARYING_SEND_OVERLAYS:
        assert f'"{overlay}"' in src or f"'{overlay}'" in src or f"<{overlay}>" in src, overlay
