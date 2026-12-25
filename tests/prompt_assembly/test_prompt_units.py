"""Wave 5 I2: shared prompt units (``scigent/prompts/units``) composed at ``compose_identity``."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from scigent.kernel import prompt_assembly as pa

_ROOT = Path(__file__).resolve().parents[2]
_UNITS = _ROOT / "scigent" / "prompts" / "units"
_HOST = (
    "Host identity.\n\n**Communication:** Lead with the answer.\n\n**Never hunt for data by walking the filesystem.** x"
)


def _manifest(**over: object) -> SimpleNamespace:
    base: dict[str, object] = dict(name="p", return_contract=False, tags=[], prompt_units=[])
    base.update(over)
    return SimpleNamespace(**base)


def test_units_compose_in_listed_order_after_identity() -> None:
    out = pa.compose_identity(
        active_agent_id="code_dev",
        manifest=_manifest(prompt_units=["active_directory", "buffered_edits"]),
        identity_text="ID TEXT\n",
        host_identity=_HOST,
    )
    a = pa.load_prompt_unit("active_directory")
    b = pa.load_prompt_unit("buffered_edits")
    assert out == f"ID TEXT\n\n{a}\n\n{b}"
    out_rev = pa.compose_identity(
        active_agent_id="code_dev",
        manifest=_manifest(prompt_units=["buffered_edits", "active_directory"]),
        identity_text="ID TEXT",
        host_identity=_HOST,
    )
    assert out_rev.index(b) < out_rev.index(a)


def test_no_units_leaves_identity_byte_identical() -> None:
    for manifest in (None, _manifest(), SimpleNamespace(name="p", return_contract=False, tags=[])):
        out = pa.compose_identity(active_agent_id="p", manifest=manifest, identity_text="ID\n", host_identity=_HOST)
        assert out == "ID\n"


def test_missing_unit_raises() -> None:
    with pytest.raises(pa.PromptAssemblyError, match="no_such_unit"):
        pa.compose_identity(
            active_agent_id="p",
            manifest=_manifest(prompt_units=["no_such_unit"]),
            identity_text="ID",
            host_identity=_HOST,
        )


@pytest.mark.parametrize("bad", ["../soul", "units/x", "Active", "", "a.md", "a b"])
def test_unit_name_is_a_bare_id(bad: str) -> None:
    with pytest.raises(pa.PromptAssemblyError):
        pa.load_prompt_unit(bad)


def test_duplicate_unit_raises() -> None:
    with pytest.raises(pa.PromptAssemblyError, match="twice"):
        pa.compose_prompt_units("ID", ["buffered_edits", "buffered_edits"])


def test_specialist_communication_unit_precedes_units() -> None:
    out = pa.compose_identity(
        active_agent_id="p",
        manifest=_manifest(tags=["specialist"], prompt_units=["buffered_edits"]),
        identity_text="ID",
        host_identity=_HOST,
    )
    assert out.index("**Communication:**") < out.index("## How your edits reach disk")


def _authored_text_files() -> list[Path]:
    roots = [_ROOT / "scigent", _ROOT / "tests"]
    out: list[Path] = []
    for root in roots:
        for path in root.rglob("*"):
            if path.suffix in {".md", ".py", ".yaml", ".txt"} and "__pycache__" not in path.parts and path.is_file():
                out.append(path)
    return out


def _sentences(text: str) -> list[str]:
    """Distinctive lines of a unit: bullet/body lines long enough to be a copied rule."""
    lines = [ln.strip().lstrip("- ").strip() for ln in text.splitlines()]
    return [ln for ln in lines if len(ln) >= 60]


@pytest.mark.parametrize("unit", ["active_directory", "buffered_edits"])
def test_unit_text_has_one_authored_home(unit: str) -> None:
    home = _UNITS / f"{unit}.md"
    probes = _sentences(home.read_text(encoding="utf-8"))
    assert probes
    for path in _authored_text_files():
        if path == home:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for probe in probes:
            assert probe not in text, f"{unit} rule copied into {path}: {probe!r}"


def test_unit_tool_names_exist_in_the_tools_registry() -> None:
    from scigent.tools.registry import get_tools_registry

    shipped = {t.name for t in get_tools_registry().list_all()}
    for unit in ("active_directory", "buffered_edits"):
        text = pa.load_prompt_unit(unit)
        mentioned = set(re.findall(r"`([a-z][a-z0-9_]+)`", text))
        tools = {n for n in mentioned if n in shipped or n.startswith(("code_", "change_", "list_"))} | (
            {"bash"} & mentioned
        )
        assert tools, unit
        assert tools <= shipped, sorted(tools - shipped)


def test_units_are_lf_and_end_with_newline() -> None:
    for path in _UNITS.glob("*.md"):
        data = path.read_bytes()
        assert b"\r\n" not in data, path
        assert data.endswith(b"\n"), path


def test_every_code_dev_manifest_lists_both_units() -> None:
    from scigent.agents.registry import AgentsRegistry

    reg = AgentsRegistry()
    code_dev = [m for m in reg.list_all() if m.name.startswith("code_dev")]
    assert code_dev
    for m in code_dev:
        assert m.prompt_units == ["active_directory", "buffered_edits"], m.name


def test_code_dev_identity_composes_through_the_registry() -> None:
    from scigent.agents.registry import AgentsRegistry

    reg = AgentsRegistry()
    m = reg.get("code_dev")
    out = pa.compose_identity(
        active_agent_id="code_dev",
        manifest=m,
        identity_text=reg.system_prompt_for("code_dev"),
        host_identity=pa.load_host_identity(),
    )
    assert out.startswith("You are **code_dev**")
    assert out.endswith(pa.load_prompt_unit("buffered_edits"))
    assert "## Your active directory" in out
    assert "## Return contract" not in out


def test_agent_defs_child_manifest_keeps_prompt_units() -> None:
    from scigent.agents.registry import AgentsRegistry
    from scigent.delegation import agent_defs

    m = AgentsRegistry().get("code_dev")
    child = agent_defs._child_manifest(m)
    assert child.prompt_units == ["active_directory", "buffered_edits"]
    assert agent_defs._child_manifest(None).prompt_units == []
