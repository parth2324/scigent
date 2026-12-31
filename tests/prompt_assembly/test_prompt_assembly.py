"""Layer-sequence pins for the ONE prompt seam (``scigent.kernel.prompt_assembly``).

Re-pins the invariants the kernel comments attribute to ``test_kernel_assembly.py`` (not ported to
this tree): the canonical layer numbering, L7/L7b omission idioms, the L8 join, the persona-manual
slot, and the (static, dynamic) split around L10.
"""

from __future__ import annotations

import ast
import os
import re
from dataclasses import fields, replace
from pathlib import Path

import pytest

from scigent.kernel import prompt_assembly as pa

_ROOT = Path(__file__).resolve().parents[2]

HOST_LAYER_SEQUENCE = [
    "## L1 — Soul (immutable hard rules)",
    "## L2 — Identity (active agent persona)",
    "## L3 — Reference cards (always loaded)",
    "## L3 — Project findings (discovered so far)",
    "## L4 — User profile",
    "## L5 — Project memory",
    "## L6 — Skills index (load body via `load_skill` tool when relevant)",
    "## Delegatable specialists",
    "## L8 — Project context",
    "## L9 — Programmatic-check reminders",
    "## L10 — Runtime metadata",
]


def _inputs(**over: object) -> pa.PromptLayerInputs:
    base = dict(
        soul_md="\nSOUL\n",
        identity="IDENTITY",
        persona_manual_parts=(),
        reference_cards="CARDS",
        findings_digest="FINDINGS",
        user_md_block="USER",
        project_memory="MEMORY",
        skills_list="SKILLS",
        persona_catalog_md="",
        system_prompt_extras="EXTRAS",
        l9_reminders="L9",
        session_id="sid",
        active_agent_id="analyst",
        role="user",
    )
    base.update(over)
    return pa.PromptLayerInputs(**base)  # type: ignore[arg-type]


def _layer_headers(text: str) -> list[str]:
    return [line for line in text.splitlines() if re.match(r"## (L\d+ |Delegatable specialists)", line)]


def test_canonical_layer_numbering_is_pinned() -> None:
    composed = pa.compose_system_prompt(_inputs(persona_catalog_md="- `analyst` — x"))
    assert _layer_headers(composed.full) == HOST_LAYER_SEQUENCE


def test_child_shape_omits_l7_and_l7b_entirely() -> None:
    full = pa.compose_system_prompt(_inputs()).full
    assert "## L7" not in full
    assert "Delegatable specialists" not in full
    assert _layer_headers(full) == [h for h in HOST_LAYER_SEQUENCE if h != "## Delegatable specialists"]


def test_l7b_header_has_no_layer_token() -> None:
    # The roster header must never look like a numbered layer (layer-sequence pins stay green).
    assert not re.match(r"## L\d", "## Delegatable specialists")


def test_placeholders_and_l8_extras() -> None:
    empty = pa.compose_system_prompt(
        _inputs(
            reference_cards="",
            findings_digest="",
            user_md_block="",
            project_memory="",
            system_prompt_extras="",
        )
    ).static
    for placeholder in (
        "(none)",
        "(no findings yet)",
        "(local user; no profile yet)",
        "(no project memory yet)",
    ):
        assert placeholder in empty
    assert "## L8 — Project context\n(none)\n" in empty
    # L8 carries only ``system_prompt_extras`` (the child brief); there is no separate standing
    # project-context source any more (project memory L5 + USER.md L4 are the only standing context).
    only_extras = pa.compose_system_prompt(_inputs()).static
    assert "## L8 — Project context\nEXTRAS\n" in only_extras


def test_prompt_layer_inputs_has_no_standing_owner_context_field() -> None:
    import dataclasses

    names = {f.name for f in dataclasses.fields(pa.PromptLayerInputs)}
    assert "system_prompt_extras" in names
    assert not any("context" in n and n.startswith("project") for n in names)


def test_memory_snapshot_drops_retired_key_and_keeps_standing_context() -> None:
    from scigent.memory.snapshot import MemorySnapshot

    legacy = {
        "reference_cards": "CARDS",
        "project_memory": "MEMORY",
        "findings_digest": "FINDINGS",
        "project_" + "context": "stale owner text",
    }
    snap = MemorySnapshot(**legacy)
    assert snap.to_dict() == {"reference_cards": "CARDS", "project_memory": "MEMORY", "findings_digest": "FINDINGS"}
    assert MemorySnapshot.model_validate(legacy).project_memory == "MEMORY"


def test_persona_manuals_sit_between_l2_and_l3() -> None:
    text = pa.compose_system_prompt(
        _inputs(persona_manual_parts=("## Persona manuals (always loaded)\n\nM", ""))
    ).static
    assert "IDENTITY\n\n## Persona manuals (always loaded)\n\nM\n\n## L3 — Reference cards" in text


def test_soul_is_stripped_and_split_is_exact() -> None:
    composed = pa.compose_system_prompt(_inputs())
    assert composed.static.startswith("## L1 — Soul (immutable hard rules)\nSOUL\n\n## L2")
    assert composed.static.endswith("## L9 — Programmatic-check reminders\nL9\n")
    assert composed.full == f"{composed.static}\n{composed.dynamic}"
    assert composed.dynamic == pa.render_runtime_metadata(
        session_id="sid", active_agent_id="analyst", role="user"
    )
    assert composed.dynamic == (
        "## L10 — Runtime metadata\nsession_id: sid · active_agent: analyst · role: user"
    )


def test_project_access_paths_end_the_prompt(monkeypatch) -> None:
    from scigent.permissions.state import ContractRow, PermissionState
    from scigent.workspace import access
    from scigent.workspace.access import AccessResolver

    state = PermissionState(None)
    state.put_contract(ContractRow("7", "/data/study", True, 1.0, "project"))
    state.put_contract(ContractRow("7", "/data/refs", False, 2.0, "project"))
    res = AccessResolver(state, ancestors=lambda _s: [], active_dir_of=lambda _s: None, project_of=lambda _s: "7")
    monkeypatch.setattr(access, "resolver", lambda *_a, **_k: res)
    paths = pa.render_access_paths("sid")
    assert set(paths.splitlines()) == {
        f"- {os.path.normpath('/data/study')} (read-write)",
        f"- {os.path.normpath('/data/refs')} (read)",
    }
    composed = pa.compose_system_prompt(_inputs(access_paths=paths))
    assert composed.full.endswith(f"Access paths granted to this session:\n{paths}")
    assert pa.compose_system_prompt(_inputs()).static == composed.static


def test_access_paths_are_the_sessions_effective_contracts(monkeypatch) -> None:
    from scigent.permissions.state import ContractRow, PermissionState
    from scigent.workspace import access
    from scigent.workspace.access import AccessResolver

    lab, run1, extra = (os.path.normpath(p) for p in ("/data/lab", "/data/lab/run1", "/data/extra"))
    state = PermissionState(None)
    state.put_contract(ContractRow("7", lab, True, 1.0, "project"))
    state.put_contract(ContractRow("host", extra, False, 2.0, "session"))
    parents = {"child": ["host"]}
    res = AccessResolver(
        state, ancestors=lambda s: parents.get(s, []), active_dir_of=lambda _s: None, project_of=lambda _s: "7"
    )
    monkeypatch.setattr(access, "resolver", lambda *_a, **_k: res)
    assert set(pa.render_access_paths("host").splitlines()) == {f"- {lab} (read-write)", f"- {extra} (read)"}
    res.narrow_child("child", [(run1, False)])
    assert pa.render_access_paths("child") == f"- {run1} (read)"


def test_access_paths_name_the_active_directory_but_not_the_scratchpad(monkeypatch, tmp_path) -> None:
    from scigent.permissions.state import PermissionState
    from scigent.workspace import access
    from scigent.workspace.access import AccessResolver

    repo, pad, kids = str(tmp_path / "repo"), str(tmp_path / "pad"), str(tmp_path / "child_sessions")
    res = AccessResolver(
        PermissionState(None),
        ancestors=lambda _s: [],
        active_dir_of=lambda _s: repo,
        scratchpad_of=lambda _s: pad,
        child_sessions_of=lambda _s: kids,
    )
    monkeypatch.setattr(access, "resolver", lambda *_a, **_k: res)
    assert pa.render_access_paths("s") == f"- {os.path.normpath(repo)} (read-write, active directory)"


def test_cached_prompt_picks_up_contract_changes_in_l10(monkeypatch) -> None:
    from scigent.kernel.agent import ScigentAgent

    agent = ScigentAgent.__new__(ScigentAgent)
    agent.session_id = "sid"
    agent._tools_schema_tokens = 0
    monkeypatch.setattr(ScigentAgent, "_active_context_budget_tokens", 100_000)
    agent._cached_system_prompt = None
    agent._cached_prompt_inputs = None
    agent.prompt_layer_inputs = lambda: _inputs(session_id="sid", access_paths="- /a (read)")
    paths = {"now": "- /a (read)"}
    monkeypatch.setattr(pa, "render_access_paths", lambda _sid: paths["now"])
    first = agent._build_system_prompt()
    agent.prompt_layer_inputs = lambda: pytest.fail("a contract change must not re-gather the static layers")
    assert agent._build_system_prompt() is first
    paths["now"] = "- /b (read-write)"
    second = agent._build_system_prompt()
    assert second.endswith("Access paths granted to this session:\n- /b (read-write)")
    assert agent._cached_system_prompt_split[0] == first.rsplit("\n## L10", 1)[0]


def test_static_layers_do_not_depend_on_l10_inputs() -> None:
    a = pa.compose_system_prompt(_inputs())
    b = pa.compose_system_prompt(_inputs(session_id="other"))
    assert a.static == b.static
    assert a.dynamic != b.dynamic


def test_compose_is_pure_function_of_every_input() -> None:
    # Every field reaches the output (none silently dropped by the seam).
    base = pa.compose_system_prompt(_inputs(persona_catalog_md="ROSTER")).full
    for f in fields(pa.PromptLayerInputs):
        if f.name == "persona_manual_parts":
            changed = replace(_inputs(persona_catalog_md="ROSTER"), persona_manual_parts=("X", ""))
        else:
            changed = replace(_inputs(persona_catalog_md="ROSTER"), **{f.name: f"Z{f.name}Z"})
        assert pa.compose_system_prompt(changed).full != base, f.name


def test_layer_headings_have_one_home() -> None:
    """The layer headings are authored ONLY in prompt_assembly (no second assembly in the kernel)."""
    needles = ["## L1 — Soul", "## L8 — Project context", "## L10 — Runtime metadata", "## L9 — Programmatic"]
    offenders = []
    for path in (_ROOT / "scigent").rglob("*.py"):
        if path.name == "prompt_assembly.py":
            continue
        text = path.read_text(encoding="utf-8")
        if not any(n in text for n in needles):
            continue  # cheap pre-filter; only files mentioning a heading are parsed (comments are fine)
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if any(n in node.value for n in needles):
                    offenders.append(f"{path.relative_to(_ROOT)}:{node.lineno}")
    assert offenders == []


def test_kernel_build_system_prompt_calls_the_seam() -> None:
    src = (_ROOT / "scigent" / "kernel" / "agent.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_build_system_prompt")
    calls = {ast.unparse(c.func) for c in ast.walk(method) if isinstance(c, ast.Call)}
    assert "_prompt_assembly.compose_system_prompt" in calls
    assert "self.prompt_layer_inputs" in calls


@pytest.mark.parametrize(
    "name",
    [
        "_PromptAssemblyError",
        "_extract_host_communication_unit",
        "_load_delegated_worker_identity",
        "_L9_HARD_LINES_HEADING",
    ],
)
def test_kernel_names_alias_the_single_home(name: str) -> None:
    from scigent.kernel import agent

    assert getattr(agent, name) is getattr(pa, name.lstrip("_"))
