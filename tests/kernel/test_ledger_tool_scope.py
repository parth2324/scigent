"""The ``ledger`` tool reaches every tool-bearing session, delegate children included
(SESSION_LEDGER.md section 2; ``capability_policy.UNIVERSAL_SESSION_TOOLS``)."""

from __future__ import annotations

import pytest

from scigent.agents.capability_policy import UNIVERSAL_SESSION_TOOLS, UNIVERSAL_TOOL_EXEMPT_PROFILES
from scigent.agents.registry import effective_tool_scope, get_agents_registry


def _bundled() -> list[object]:
    registry = get_agents_registry()
    return (
        [registry.get(name) for name in registry.names()] if hasattr(registry, "names") else list(registry.list_all())
    )


def test_universal_set_names_the_ledger_tool() -> None:
    assert "ledger" in UNIVERSAL_SESSION_TOOLS


def test_every_tool_bearing_bundled_persona_advertises_the_ledger() -> None:
    personas = [m for m in _bundled() if m is not None]
    assert personas
    checked = 0
    for manifest in personas:
        scope = effective_tool_scope(manifest)  # type: ignore[arg-type]
        profile = getattr(manifest, "capability_profile", None)
        if scope == ["*"]:
            continue
        if profile in UNIVERSAL_TOOL_EXEMPT_PROFILES:
            assert "ledger" not in scope, manifest.name  # type: ignore[attr-defined]
            continue
        assert "ledger" in scope, manifest.name  # type: ignore[attr-defined]
        checked += 1
    names = {m.name for m in personas}  # type: ignore[attr-defined]
    for expected in {"scigent_host", "analyst", "scout", "lit_search", "websearch"} & names:
        assert "ledger" in effective_tool_scope(get_agents_registry().get(expected)), expected  # type: ignore[arg-type]
    assert checked >= 2


@pytest.mark.parametrize("persona", ["analyst", "scout", "lit_search", "websearch"])
def test_persona_child_resolution_keeps_the_ledger(persona: str) -> None:
    from scigent.config import ScigentConfig
    from scigent.delegation.spawn import _resolve_child_scope

    if get_agents_registry().get(persona) is None:
        pytest.skip(f"{persona} not bundled")
    resolved = _resolve_child_scope(
        persona=persona, tool_allowlist="", parent_tools=[], parent_declared_tool_scope=None, config=ScigentConfig()
    )
    assert "error" not in resolved, resolved
    assert "ledger" in {t.name for t in resolved["child_tools"]}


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
