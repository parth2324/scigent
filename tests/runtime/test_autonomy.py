"""Autonomy modes 0-3 (throttling plan §C; owner decisions X4 / Q5): store, inheritance, unit text."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path

import pytest

from scigent.runtime import autonomy

_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def mode_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> autonomy.ModeStore:
    """A store in a temp settings dir (never the real per-user dir), installed as the process store."""
    monkeypatch.setenv("SCIGENT_HOME", str(tmp_path / "home"))
    st = autonomy.ModeStore(tmp_path / "settings" / autonomy.STORE_FILE)
    autonomy.install_store(st)
    yield st
    autonomy.install_store(None)


def _lineage(parents: dict[str, str]):
    """An ``ancestors`` function over a child -> parent map (reflexive, nearest first)."""

    def ancestors(session_id: str) -> Iterable[str]:
        yield session_id
        cur = session_id
        while cur in parents:
            cur = parents[cur]
            yield cur

    return ancestors


# -- coercion ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [4, -1, "2", None, True, 1.0])
def test_coerce_mode_rejects_everything_but_0_to_3(bad: object) -> None:
    with pytest.raises(ValueError):
        autonomy.coerce_mode(bad)


def test_modes_match_the_ui_contract() -> None:
    from scigent.platforms.qt.contracts import DEFAULT_THROTTLE_MODE, ThrottleMode

    assert tuple(int(m) for m in ThrottleMode) == autonomy.AUTONOMY_MODES
    # 1:1 by name too: the UI enum mirrors the runtime constants (autonomy.py is the mapping home)
    assert {m.name: int(m) for m in ThrottleMode} == {
        name: getattr(autonomy, name) for name in ("STEP_BY_STEP", "PLAN_FIRST", "CHECKPOINTS", "AUTONOMOUS")
    }
    assert int(DEFAULT_THROTTLE_MODE) == autonomy.DEFAULT_MODE == autonomy.AUTONOMOUS


# -- persistence outside SCIGENT_HOME ------------------------------------------------------------------


def test_store_persists_across_instances_and_processes_read_the_file(mode_store: autonomy.ModeStore) -> None:
    assert not mode_store.is_configured() and not mode_store.path.exists()
    mode_store.set_session("s1", 0)
    mode_store.set_default(2)
    again = autonomy.ModeStore(mode_store.path)  # a fresh reader (e.g. the session-host process)
    assert again.explicit("s1") == 0 and again.default() == 2
    doc = json.loads(mode_store.path.read_text(encoding="utf-8"))
    assert doc == {"version": 1, "default": 2, "sessions": {"s1": 0}}
    assert b"\r\n" not in mode_store.path.read_bytes()
    # another writer's change is picked up by the cached reader
    again.set_session("s1", None)
    assert mode_store.explicit("s1") is None
    mode_store.set_default(None)
    assert not autonomy.ModeStore(mode_store.path).is_configured()


def test_store_inside_scigent_home_is_refused(tmp_path: Path) -> None:
    home = tmp_path / "home"
    st = autonomy.ModeStore(home / "cfg" / autonomy.STORE_FILE, scigent_home=home)
    assert st.refused
    with pytest.raises(autonomy.AutonomyStoreError):
        st.set_session("s1", 0)
    assert not (home / "cfg").exists()
    # even a file planted there is ignored
    (home / "cfg").mkdir(parents=True)
    (home / "cfg" / autonomy.STORE_FILE).write_text('{"sessions": {"s1": 3}, "default": 3}', encoding="utf-8")
    assert st.explicit("s1") is None and not st.is_configured()


def test_settings_dir_is_outside_scigent_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCIGENT_LAUNCHER_DATA_DIR", raising=False)
    monkeypatch.setenv("SCIGENT_HOME", str(tmp_path / "home"))
    assert not autonomy._inside(autonomy.settings_dir(), tmp_path / "home")
    monkeypatch.setenv("SCIGENT_LAUNCHER_DATA_DIR", str(tmp_path / "data"))
    assert autonomy.settings_dir() == tmp_path / "data" / "config"  # the launcher's own config dir


def test_corrupt_or_invalid_entries_read_as_absent(mode_store: autonomy.ModeStore) -> None:
    mode_store.path.parent.mkdir(parents=True)
    mode_store.path.write_text("{not json", encoding="utf-8")
    assert not mode_store.is_configured()
    mode_store.path.write_text(json.dumps({"default": 7, "sessions": {"a": 1, "b": "0", "c": True}}), encoding="utf-8")
    assert mode_store.snapshot() == {"sessions": {"a": 1}}
    with pytest.raises(ValueError):
        mode_store.set_session("a", 9)


# -- inheritance (any depth, narrowing only) -------------------------------------------------------------


def test_unconfigured_reads_default_and_injects_nothing(mode_store: autonomy.ModeStore) -> None:
    def boom(_sid: str) -> Iterable[str]:
        raise AssertionError("no lineage walk when nothing is configured")

    res = autonomy.resolve("s1", ancestors=boom)
    assert res == autonomy.ModeResolution(autonomy.DEFAULT_MODE, False, None)
    assert autonomy.turn_overlay("s1", ancestors=boom) == ""
    assert autonomy.spawn_refusal("s1", ancestors=boom) is None


def test_children_inherit_at_any_depth_and_only_narrow(mode_store: autonomy.ModeStore) -> None:
    lineage = _lineage({"c1": "root", "c2": "c1", "c3": "c2", "c4": "c3"})
    mode_store.set_session("root", 1)
    for sid in ("root", "c1", "c2", "c3", "c4"):
        assert autonomy.resolve(sid, ancestors=lineage) == autonomy.ModeResolution(1, True, "root")
    mode_store.set_session("c2", 3)  # a child cannot widen past its ancestors
    assert autonomy.effective_mode("c4", ancestors=lineage) == 1
    mode_store.set_session("c2", 0)  # but it can narrow, for itself and its own subtree
    assert autonomy.effective_mode("c1", ancestors=lineage) == 1
    assert autonomy.resolve("c4", ancestors=lineage) == autonomy.ModeResolution(0, True, "c2")


def test_global_default_applies_to_roots_without_a_choice(mode_store: autonomy.ModeStore) -> None:
    lineage = _lineage({"c1": "root"})
    mode_store.set_default(2)
    assert autonomy.resolve("c1", ancestors=lineage) == autonomy.ModeResolution(2, True, "default")
    mode_store.set_session("root", 3)  # an explicit root choice beats the default
    assert autonomy.resolve("c1", ancestors=lineage) == autonomy.ModeResolution(3, True, "root")


def test_broken_or_cyclic_lineage_reads_as_a_root(mode_store: autonomy.ModeStore) -> None:
    mode_store.set_session("p", 0)

    def broken(_sid: str) -> Iterable[str]:
        raise RuntimeError("db down")

    assert autonomy.effective_mode("c", ancestors=broken) == autonomy.DEFAULT_MODE
    assert autonomy.effective_mode("c", ancestors=_lineage({"c": "p", "p": "c"})) == 0


def test_default_lineage_reads_delegate_edges_from_the_state_db(
    mode_store: autonomy.ModeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, dict]] = []

    class FakeDB:
        def session_ancestors(self, session_id: str, **kw: object) -> Iterable[str]:
            calls.append((session_id, kw))
            return iter([session_id, "root"])

    import scigent.state.db as db_mod

    monkeypatch.setattr(db_mod, "get_state_db", lambda: FakeDB())
    mode_store.set_session("root", 0)
    assert autonomy.effective_mode("child") == 0
    assert calls == [("child", {"max_depth": autonomy.MAX_CHAIN_HOPS, "spawn_kind": "delegate"})]


# -- the one authored unit -------------------------------------------------------------------------------


def test_unit_file_has_every_section_and_mode_text_composes_them() -> None:
    names = set(re.findall(r"^<!-- section: ([a-z0-9-]+) -->", autonomy.UNIT_FILE.read_text("utf-8"), re.M))
    assert names == {"frame", "mode-0", "mode-1", "mode-2", "mode-3", "asking", "spawn-refused"}
    asking = autonomy.unit_section("asking")
    for mode in autonomy.AUTONOMY_MODES:
        text = autonomy.mode_text(mode)
        assert text.startswith(f'<autonomy-mode level="{mode}">') and text.endswith("</autonomy-mode>")
        assert autonomy.unit_section(f"mode-{mode}") in text
        assert (asking in text) == (mode != autonomy.AUTONOMOUS)
        assert "{{" not in text
    assert "no sub-agents" in autonomy.mode_text(0)


def test_mode_texts_have_one_authored_home() -> None:
    """CLAUDE.md: no other source or prompt file carries the mode texts."""
    probes = [autonomy.unit_section(n).split(".")[0] for n in ("mode-0", "mode-1", "mode-2", "mode-3", "asking")]
    probes.append(autonomy.unit_section("spawn-refused").split(":")[0])
    hits: list[str] = []
    for path in (_ROOT / "scigent").rglob("*"):
        if path.suffix not in {".py", ".md", ".yaml", ".yml", ".txt", ".json"} or path == autonomy.UNIT_FILE:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        hits += [f"{path.relative_to(_ROOT)}: {p!r}" for p in probes if p in text]
    assert hits == []


def test_turn_overlay_renders_the_effective_mode(mode_store: autonomy.ModeStore) -> None:
    lineage = _lineage({"c1": "root"})
    mode_store.set_session("root", 2)
    assert autonomy.turn_overlay("c1", ancestors=lineage) == autonomy.mode_text(2)
    mode_store.set_session("root", 3)  # once chosen, mode 3 is injected too (it un-says an earlier mode)
    assert autonomy.turn_overlay("c1", ancestors=lineage) == autonomy.mode_text(3)


def test_spawn_refusal_only_at_mode_0(mode_store: autonomy.ModeStore) -> None:
    lineage = _lineage({"c1": "root"})
    for mode in (1, 2, 3):
        mode_store.set_session("root", mode)
        assert autonomy.spawn_refusal("c1", ancestors=lineage) is None
    mode_store.set_session("root", 0)
    refusal = autonomy.spawn_refusal("c1", ancestors=lineage)
    assert refusal == {
        "ok": False,
        "error": "autonomy_mode_forbids_delegation",
        "autonomy_mode": 0,
        "hint": autonomy.unit_section("spawn-refused"),
    }
