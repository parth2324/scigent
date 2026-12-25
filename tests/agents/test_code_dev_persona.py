"""Wave 5 I1: the bundled ``code_dev`` persona, its capability row and the root-persona predicate."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from scigent.agents import capability_policy as cp
from scigent.agents import registry as reg
from scigent.code_dev import interfaces as ifc
from scigent.kernel import host_session as hs

_ROOT = Path(__file__).resolve().parents[2]
_BUNDLED = _ROOT / "scigent" / "agents" / "_bundled"


@pytest.fixture(scope="module")
def registry() -> reg.AgentsRegistry:
    return reg.AgentsRegistry()


def test_code_dev_profile_has_no_builtins_and_no_meta() -> None:
    assert "code_dev" in cp.PROFILES
    assert cp.profile_builtins("code_dev") == frozenset()
    assert cp.profile_grants_meta("code_dev") is False
    assert set(cp._PROFILE_BUILTINS) == set(cp.PROFILES) == set(cp._PROFILE_META)


def test_code_dev_capability_denies_every_native_file_builtin(registry: reg.AgentsRegistry) -> None:
    cap = cp.resolve_capability(registry.get("code_dev"))
    assert cap.builtins == frozenset()
    assert cap.denied_builtins == frozenset(cp.ALL_BUILTINS)
    for name in cp.ALL_BUILTINS:
        assert not cap.allows(name)
    # The code-dev shell is the registry tool ``bash``, distinct from the native ``Bash`` builtin.
    assert cap.classify("bash") is cp.Namespace.REGISTRY


def test_code_dev_persona_loads_with_units_and_root_flag(registry: reg.AgentsRegistry) -> None:
    m = registry.get("code_dev")
    assert m is not None
    assert m.capability_profile == "code_dev"
    assert m.root_selectable is True
    assert m.prompt_units == ["active_directory", "buffered_edits"]
    assert registry.is_bundled("code_dev")
    prompt = registry.system_prompt_for("code_dev")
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


def test_code_dev_is_not_a_delegatable_specialist(registry: reg.AgentsRegistry) -> None:
    assert "code_dev" not in {m.name for m in registry.delegatable_specialists()}


def test_root_personas_equal_the_root_selectable_set(registry: reg.AgentsRegistry) -> None:
    assert {m.name for m in registry.root_selectable_personas()} == set(hs.ROOT_PERSONAS)
    assert {m.name for m in registry.list_all() if m.root_selectable} == set(hs.ROOT_PERSONAS)


def test_root_personas_are_system_persona_names() -> None:
    assert hs.ROOT_PERSONAS <= reg._SYSTEM_PERSONA_NAMES
    assert reg._SYSTEM_PERSONA_NAMES.isdisjoint(reg._RESERVED_PERSONA_NAMES)


def test_is_root_persona() -> None:
    assert hs.is_root_persona(None)
    assert hs.is_root_persona("scigent_host")
    assert hs.is_root_persona("code_dev")
    assert not hs.is_root_persona("analyst")
    assert not hs.is_root_persona("delegate_worker")


def test_science_personas_declare_no_units_and_are_not_root(registry: reg.AgentsRegistry) -> None:
    for m in registry.list_all():
        if m.name in hs.ROOT_PERSONAS:
            continue
        assert m.prompt_units == [], m.name
        assert m.root_selectable is False, m.name


def test_authored_manifest_cannot_claim_root_selectable(tmp_path: Path) -> None:
    raw = yaml.safe_load((_BUNDLED / "code_dev.yaml").read_text(encoding="utf-8"))
    raw["name"] = "my_coder"
    m = reg.AgentManifest(**raw)
    out = reg._strip_authored_root_selectable(m, path=tmp_path / "my_coder.yaml", label="user")
    assert out.root_selectable is False
    assert out.prompt_units == m.prompt_units


def test_bundled_persona_files_use_lf_endings() -> None:
    for path in (_BUNDLED / "code_dev.yaml", _BUNDLED / "prompts" / "code_dev.system_prompt.md"):
        assert b"\r\n" not in path.read_bytes(), path
