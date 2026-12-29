"""Wave 5 I1: the bundled ``code_dev`` persona, its capability row and the root-persona predicate."""

from __future__ import annotations

import pytest

from scigent.agents import capability_policy as cp
from scigent.agents import registry as reg
from scigent.code_dev import interfaces as ifc
from scigent.kernel import host_session as hs

@pytest.fixture(scope="module")
def registry() -> reg.AgentsRegistry:
    return reg.AgentsRegistry()


def test_code_dev_capability_denies_every_native_file_builtin(registry: reg.AgentsRegistry) -> None:
    cap = cp.resolve_capability(registry.get("code_dev"))
    assert cap.builtins == frozenset()
    assert cap.denied_builtins == frozenset(cp.ALL_BUILTINS)
    for name in cp.ALL_BUILTINS:
        assert not cap.allows(name)
    # The code-dev shell is the registry tool ``bash``, distinct from the native ``Bash`` builtin.
    assert cap.classify("bash") is cp.Namespace.REGISTRY


def test_code_dev_persona_loads_as_a_delegatable_specialist(registry: reg.AgentsRegistry) -> None:
    m = registry.get("code_dev")
    assert m is not None
    assert m.capability_profile == "code_dev"
    assert not hs.is_root_persona("code_dev")
    assert m in registry.delegatable_specialists()
    assert "## Your active directory" in (registry.get_system_prompt("code_dev") or "")
    prompt = registry.get_system_prompt("code_dev")
    assert prompt and "code_dev" in prompt


def test_code_dev_reach_mirrors_scope_and_names_real_tools(registry: reg.AgentsRegistry) -> None:
    from scigent.tools.registry import get_tools_registry

    m = registry.get("code_dev")
    assert m is not None
    assert m.tool_reachable == m.tool_scope
    shipped = frozenset(t.name for t in get_tools_registry().list_all())
    assert cp.unsatisfied_declarations(m, shipped_tool_names=shipped) == ()
    # Every canonical code-dev tool is advertised.
    assert ifc.CODE_DEV_TOOLS <= set(m.tool_scope)
    # No native builtin and no delegation tool until the code-dev delegation path exists (I7).
    assert not set(m.tool_scope) & set(cp.ALL_BUILTINS)
    assert not set(m.tool_scope) & {"delegate_task", "delegate_parallel"}
