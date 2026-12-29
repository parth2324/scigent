"""WS3: the per-turn active-directory line."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from scigent.code_dev.interfaces import BufferStatus
from scigent.code_dev.workspace import turn_context
from scigent.code_dev.workspace.active_dir import make_active_dir
from scigent.code_dev.workspace.turn_context import TURN_LINE_PREFIX, active_dir_turn_lines, is_code_persona


def _code(agent_id: str | None) -> bool:
    return agent_id == "code_dev"


def _row(persona: str, active_dir: object, **extra: object) -> dict[str, object]:
    return {"active_agent_id": persona, "active_dir": active_dir, **extra}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    return tmp_path


def _logical(p: Path) -> str:
    return make_active_dir(str(p)).logical


@pytest.mark.parametrize("persona", ["scigent_host", "analyst", "librarian", "", None])
def test_empty_for_non_code_personas(repo: Path, persona: str | None) -> None:
    row = {"active_agent_id": persona, "active_dir": str(repo), "write_root": str(repo)}
    assert active_dir_turn_lines(row, is_code=_code) == []


@pytest.mark.parametrize("value", [None, "", "   ", "relative/dir", "bad\x00path", 42])
def test_empty_for_code_persona_without_usable_dir(value: object) -> None:
    assert active_dir_turn_lines(_row("code_dev", value), is_code=_code) == []


def test_empty_for_row_without_the_column() -> None:
    assert active_dir_turn_lines({"active_agent_id": "code_dev"}, is_code=_code) == []


def test_root_line(repo: Path) -> None:
    lines = active_dir_turn_lines(_row("code_dev", str(repo), write_root=str(repo)), is_code=_code)
    assert lines == [f"{TURN_LINE_PREFIX}{_logical(repo)}"]


def test_child_line_names_its_place_under_the_parent(repo: Path) -> None:
    child = repo / "src" / "pkg"
    row = _row("code_dev", str(child), write_root=str(child))
    by_path = active_dir_turn_lines(row, parent=str(repo), is_code=_code)
    by_row = active_dir_turn_lines(row, parent={"active_dir": str(repo)}, is_code=_code)
    by_obj = active_dir_turn_lines(row, parent=make_active_dir(str(repo)), is_code=_code)
    assert by_path == by_row == by_obj == [f"{TURN_LINE_PREFIX}{_logical(child)} (inside parent's ./src/pkg)"]


def test_child_equal_to_parent_or_outside_it_has_no_parent_note(repo: Path, tmp_path_factory) -> None:
    row = _row("code_dev", str(repo), write_root=str(repo))
    assert active_dir_turn_lines(row, parent=str(repo), is_code=_code) == [f"{TURN_LINE_PREFIX}{_logical(repo)}"]
    other = tmp_path_factory.mktemp("elsewhere")
    assert "inside parent" not in active_dir_turn_lines(row, parent=str(other), is_code=_code)[0]


def test_write_root_shown_only_when_it_differs(repo: Path) -> None:
    sub = repo / "src"
    lines = active_dir_turn_lines(_row("code_dev", str(sub), write_root=str(repo)), is_code=_code)
    assert lines == [f"{TURN_LINE_PREFIX}{_logical(sub)} (write root: {_logical(repo)})"]


def test_buffer_note(repo: Path) -> None:
    row = _row("code_dev", str(repo))
    idle = BufferStatus(root=str(repo), pending_regions=0, pending_bytes=0, failed_regions=0, last_flush_ts=None)
    busy = BufferStatus(root=str(repo), pending_regions=3, pending_bytes=90, failed_regions=0, last_flush_ts=1.0)
    bad = BufferStatus(root=str(repo), pending_regions=0, pending_bytes=0, failed_regions=2, last_flush_ts=1.0)
    assert active_dir_turn_lines(row, buffer=idle, is_code=_code) == [f"{TURN_LINE_PREFIX}{_logical(repo)}"]
    assert active_dir_turn_lines(row, buffer=busy, is_code=_code)[0].endswith("(buffer: 3 pending)")
    assert active_dir_turn_lines(row, buffer=bad, is_code=_code)[0].endswith("(buffer: 0 pending, 2 failed)")


def test_missing_directory_note_and_probe_opt_out(repo: Path) -> None:
    gone = repo / "gone"
    row = _row("code_dev", str(gone))
    assert active_dir_turn_lines(row, is_code=_code) == [
        f"{TURN_LINE_PREFIX}{_logical(gone)} (missing: call change_directory)"
    ]
    assert active_dir_turn_lines(row, is_code=_code, is_dir=None) == [f"{TURN_LINE_PREFIX}{_logical(gone)}"]

    def boom(_: str) -> bool:
        raise PermissionError("denied")

    assert "missing" in active_dir_turn_lines(row, is_code=_code, is_dir=boom)[0]


def test_all_notes_in_fixed_order(repo: Path) -> None:
    child = repo / "src" / "pkg"
    status = BufferStatus(root=str(repo), pending_regions=1, pending_bytes=1, failed_regions=1, last_flush_ts=None)
    row = _row("code_dev", str(child), write_root=str(repo / "src"))
    (line,) = active_dir_turn_lines(row, parent=str(repo), buffer=status, is_code=_code)
    assert line == (
        f"{TURN_LINE_PREFIX}{_logical(child)} (inside parent's ./src/pkg; write root: {_logical(repo / 'src')}; "
        "buffer: 1 pending, 1 failed)"
    )


def test_orm_like_row(repo: Path) -> None:
    @dataclass
    class Row:
        active_agent_id: str
        active_dir: str

    assert active_dir_turn_lines(Row("code_dev", str(repo)), is_code=_code) == [f"{TURN_LINE_PREFIX}{_logical(repo)}"]
    assert active_dir_turn_lines(SimpleNamespace(active_agent_id="code_dev"), is_code=_code) == []
    assert active_dir_turn_lines(None, is_code=_code) == []


def test_pathlike_active_dir(repo: Path) -> None:
    assert active_dir_turn_lines(_row("code_dev", repo), is_code=_code) == [f"{TURN_LINE_PREFIX}{_logical(repo)}"]


def test_single_line_no_newlines(repo: Path) -> None:
    (line,) = active_dir_turn_lines(_row("code_dev", str(repo)), is_code=_code)
    assert "\n" not in line and line.startswith(TURN_LINE_PREFIX)


# --- default persona predicate -----------------------------------------------------------------


class _FakeRegistry:
    def __init__(self, manifests: dict[str, object]) -> None:
        self._m = manifests

    def get(self, name: str) -> object | None:
        return self._m.get(name)


def _patch_registry(monkeypatch: pytest.MonkeyPatch, factory) -> None:
    import scigent.agents.registry as registry

    monkeypatch.setattr(registry, "get_agents_registry", factory)


def test_default_predicate_by_name_needs_no_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*_a, **_k):
        raise AssertionError("registry must not be consulted for a code_dev name")

    _patch_registry(monkeypatch, explode)
    assert is_code_persona("code_dev") and is_code_persona("code_dev_arm_c")
    assert not is_code_persona(None) and not is_code_persona("")


def test_default_predicate_uses_prompt_units(monkeypatch: pytest.MonkeyPatch) -> None:
    reg = _FakeRegistry(
        {
            "scigent_host": SimpleNamespace(name="scigent_host"),  # predates prompt_units
            "analyst": SimpleNamespace(prompt_units=[]),
            "rust_dev": SimpleNamespace(prompt_units=["active_directory", "buffered_edits"]),
        }
    )
    _patch_registry(monkeypatch, lambda *_a, **_k: reg)
    assert not is_code_persona("scigent_host")
    assert not is_code_persona("analyst")
    assert not is_code_persona("unknown_persona")
    assert is_code_persona("rust_dev")


def test_default_predicate_survives_a_registry_fault(monkeypatch: pytest.MonkeyPatch, repo: Path) -> None:
    def broken(*_a, **_k):
        raise RuntimeError("registry down")

    _patch_registry(monkeypatch, broken)
    assert not is_code_persona("scigent_host")
    assert active_dir_turn_lines(_row("scigent_host", str(repo))) == []
    assert active_dir_turn_lines(_row("code_dev", str(repo))) == [f"{TURN_LINE_PREFIX}{_logical(repo)}"]


def test_wording_has_one_home() -> None:
    """The turn-line wording lives only in turn_context.py (CLAUDE.md one-home rule)."""
    root = Path(turn_context.__file__).resolve().parents[2]
    hits = []
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            if name.endswith((".py", ".md", ".yaml")):
                p = Path(dirpath) / name
                if "missing: call change_directory" in p.read_text(encoding="utf-8", errors="replace"):
                    hits.append(p.name)
    assert hits == ["turn_context.py"]
