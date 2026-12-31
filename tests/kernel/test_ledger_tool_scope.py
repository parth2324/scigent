"""The ``ledger`` tool is advertised only to orchestrator-profile personas (and an ad-hoc host child)."""

from __future__ import annotations

import pytest

from scigent.agents.registry import effective_tool_scope, get_agents_registry


def _bundled() -> list[object]:
    registry = get_agents_registry()
    return (
        [registry.get(name) for name in registry.names()] if hasattr(registry, "names") else list(registry.list_all())
    )


def test_only_orchestrator_personas_advertise_the_ledger() -> None:
    personas = [m for m in _bundled() if m is not None and m.tool_scope != ["*"]]  # type: ignore[attr-defined]
    assert personas
    for manifest in personas:
        has_ledger = "ledger" in effective_tool_scope(manifest)  # type: ignore[arg-type]
        assert has_ledger == (manifest.capability_profile == "orchestrator"), manifest.name  # type: ignore[attr-defined]


@pytest.mark.parametrize("persona", ["analyst", "librarian", "code_dev"])
def test_persona_child_resolution_has_no_ledger(persona: str) -> None:
    from scigent.config import ScigentConfig
    from scigent.delegation.spawn import _resolve_child_scope

    if get_agents_registry().get(persona) is None:
        pytest.skip(f"{persona} not bundled")
    resolved = _resolve_child_scope(
        persona=persona, tool_allowlist="", parent_tools=[], parent_declared_tool_scope=None, config=ScigentConfig()
    )
    assert "error" not in resolved, resolved
    assert "ledger" not in {t.name for t in resolved["child_tools"]}


def test_adhoc_host_child_is_not_stripped_of_the_ledger() -> None:
    from scigent.config import ScigentConfig
    from scigent.delegation.spawn import _resolve_child_scope
    from scigent.tools.registry import get_tools_registry

    host = get_agents_registry().get("scigent_host")
    assert host is not None
    assert "ledger" not in host.tool_scope  # reached the host only through direct registration
    parent_tools = get_tools_registry().resolve_scope(effective_tool_scope(host), config=ScigentConfig())
    assert "ledger" in {t.name for t in parent_tools}
    resolved = _resolve_child_scope(
        persona="",
        tool_allowlist="",
        parent_tools=parent_tools,
        parent_declared_tool_scope=list(host.tool_scope),
        config=ScigentConfig(),
    )
    assert "error" not in resolved, resolved
    assert "ledger" in {t.name for t in resolved["child_tools"]}
