"""Pure tests of scigent.sessions.fork: policy table, transcript analysis, stub writer, offline
fork with an explicit config dir (synthetic transcripts; no CLI process, no DB)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from session_fork.synthetic import TranscriptBuilder

from scigent.sessions import fork as F

DELEGATE = "mcp__scigent_tools__delegate_parallel"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ------------------------------------------------------------------ policy table


def test_policy_table_covers_every_mode_and_matches_plan() -> None:
    assert set(F.POLICIES) == set(F.FORK_MODES) == {"branch", "delegation", "context", "recovery"}
    b = F.POLICIES["branch"]
    assert (b.creates_session_row, b.visible_to_user, b.offline_cli_fork) == (True, True, True)
    assert (b.children, b.delegations, b.background_jobs) == ("stub", "stub", "stub")
    d = F.POLICIES["delegation"]
    assert not d.creates_session_row and not d.visible_to_user and d.stub_text_from_caller
    assert F.POLICIES["context"].offline_cli_fork is False
    r = F.POLICIES["recovery"]
    assert not r.creates_session_row
    # LEDGER_ONLY.md: the memo/brief/ask policy columns are gone.
    assert not any(hasattr(b, field) for field in ("memo", "brief", "pending_ask_user"))
    # Only branch mints rows; the DB side agrees.
    from scigent.state.db import StateDB

    assert {m for m, p in F.POLICIES.items() if p.creates_session_row} == set(StateDB._ROW_MINTING_FORK_MODES)


def test_kill_switch_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(F.FORK_PRIMITIVE_ENV, raising=False)
    assert F.fork_primitive_enabled() is False
    monkeypatch.setenv(F.FORK_PRIMITIVE_ENV, "1")
    assert F.fork_primitive_enabled() is True
    monkeypatch.setenv(F.FORK_PRIMITIVE_ENV, "off")
    assert F.fork_primitive_enabled() is False


def test_bare_tool_name() -> None:
    assert F.bare_tool_name(DELEGATE) == "delegate_parallel"
    assert F.bare_tool_name("mcp__a_b__resume_delegation") == "resume_delegation"
    assert F.bare_tool_name("Agent") == "Agent"


# ------------------------------------------------------------------ transcript analysis


def test_dangling_and_redispatch_detection() -> None:
    t = TranscriptBuilder()
    t.user("one")
    t.assistant_text("reply")
    t.user("go")
    t.assistant_tool_uses(("tu_1", DELEGATE, {"briefs": []}), ("tu_2", "Read", {"file_path": "x"}))
    dangling = F.dangling_tool_uses(t.entries)
    assert [c.tool_use_id for c in dangling] == ["tu_1", "tu_2"]
    assert [c.tool_use_id for c in F.redispatch_hazards(t.entries)] == ["tu_1"]
    with pytest.raises(F.RedispatchHazard):
        F.assert_no_redispatch(t.entries)
    t.tool_result("tu_1", "real result")
    t.tool_result("tu_2", "real result")
    assert F.dangling_tool_uses(t.entries) == []
    F.assert_no_redispatch(t.entries)


def test_dangling_before_a_later_user_entry_is_inconsistent() -> None:
    t = TranscriptBuilder()
    t.user("go")
    t.assistant_tool_uses(("tu_1", "Read", {}))
    t.user("next prompt without a result")
    with pytest.raises(F.ForkError):
        F.dangling_tool_uses(t.entries)


# ------------------------------------------------------------------ stub entry


def test_build_stub_entry_shape() -> None:
    t = TranscriptBuilder()
    t.user("go")
    last = t.assistant_tool_uses(("tu_1", DELEGATE, {}), ("tu_2", "Agent", {}))
    entry = F.build_stub_entry(t.entries, [("tu_1", "S1"), ("tu_2", "S2")], session_id="fork-sid")
    assert entry["parentUuid"] == last and entry["type"] == "user" and entry["isSidechain"] is False
    assert entry["sessionId"] == "fork-sid" and entry["promptId"] == t.entries[0]["promptId"]
    for key in ("cwd", "entrypoint", "version", "gitBranch", "userType"):
        assert entry[key] == t.entries[-1][key]
    assert entry["message"] == {
        "role": "user",
        "content": [
            {"tool_use_id": "tu_1", "type": "tool_result", "content": "S1"},
            {"tool_use_id": "tu_2", "type": "tool_result", "content": "S2"},
        ],
    }
    assert "toolUseResult" not in entry and "sourceToolAssistantUUID" not in entry
    with pytest.raises(ValueError):
        F.build_stub_entry(t.entries, [])


def test_append_stub_is_noop_without_dangling(tmp_path: Path) -> None:
    t = TranscriptBuilder()
    t.user("one")
    t.assistant_text("reply")
    path = t.write(tmp_path / "s.jsonl")
    before = _sha(path)
    assert F.append_stub_tool_results(path, {}) == (None, [])
    assert _sha(path) == before


def test_append_stub_answers_every_dangling_call(tmp_path: Path) -> None:
    t = TranscriptBuilder()
    t.user("go")
    t.assistant_tool_uses(("tu_1", DELEGATE, {}), ("tu_2", "Read", {"path": "x"}))
    path = t.write(tmp_path / "s.jsonl")
    with pytest.raises(F.ForkError):
        F.append_stub_tool_results(path, {"tu_1": "only one"})
    entry, calls = F.append_stub_tool_results(path, lambda c: f"stub for {c.bare_name}")
    assert [c.tool_use_id for c in calls] == ["tu_1", "tu_2"]
    entries = F.read_chain_entries(path)
    assert entries[-1]["uuid"] == entry["uuid"]
    assert F.dangling_tool_uses(entries) == [] and F.redispatch_hazards(entries) == []


def test_default_stub_texts() -> None:
    ref = F.ToolUseRef("tu", DELEGATE, {}, "a")
    other = F.ToolUseRef("tu", "Read", {}, "a")
    for mode in ("branch", "delegation", "recovery"):
        for call in (ref, other):
            assert F.default_stub_text(mode, call, parent_label="S1").startswith(F.STUB_MARKER)
    branch = F.default_stub_text("branch", ref, parent_label="S1")
    assert "delegate_parallel" in branch and "S1" in branch and "re-run" in branch
    assert "in flight" in F.default_stub_text("branch", other, parent_label="S1")
    assert "process was lost" in F.default_stub_text("recovery", ref, parent_label="S1")
    with pytest.raises(ValueError):
        F.default_stub_text("context", ref, parent_label="S1")


def test_stub_text_has_one_authored_home() -> None:
    """The stub bodies are model-facing runtime text: one authored home (CLAUDE.md)."""
    root = Path(F.__file__).resolve().parents[1]
    hits = [
        p.relative_to(root).as_posix()
        for p in root.rglob("*.py")
        if F.STUB_MARKER in p.read_text(encoding="utf-8", errors="ignore")
    ]
    assert hits == ["sessions/fork.py"]


# ------------------------------------------------------------------ complex-state policy


def test_plan_fork_state_branch_never_copies() -> None:
    inputs = F.ComplexStateInputs(
        children=({"id": "c1", "status": "completed"}, {"id": "c2", "status": "awaiting_background"}),
    )
    state = F.plan_fork_state("branch", inputs, source_session_id="S1")
    assert state["v"] == F.FORK_STATE_VERSION and state["mode"] == "branch"
    assert state["child_stubs"] == [
        {"kind": "delegation", "child_session_id": "c1", "status_at_fork": "completed", "lives_in_session_id": "S1"},
        {
            "kind": "background_job",
            "child_session_id": "c2",
            "status_at_fork": "awaiting_background",
            "lives_in_session_id": "S1",
        },
    ]
    assert set(state) == {"v", "mode", "source_session_id", "child_stubs"}
    json.dumps(state)  # JSON-serializable
    empty = F.plan_fork_state("branch", F.ComplexStateInputs(), source_session_id="S1")
    assert empty["child_stubs"] == []
    for mode in ("delegation", "context", "recovery"):
        with pytest.raises(ValueError):
            F.plan_fork_state(mode, inputs, source_session_id="S1")
    with pytest.raises(ValueError):
        F.plan_fork_state("bogus", inputs, source_session_id="S1")


# ------------------------------------------------------------------ offline fork (synthetic, explicit config dir)


def _dangling_session(cfg: Path) -> tuple[TranscriptBuilder, str, str, Path]:
    t = TranscriptBuilder()
    t.user("first")
    a1 = t.assistant_text("first reply")
    t.user("DELEGATE")
    cut = t.assistant_tool_uses(("toolu_d1", DELEGATE, {"briefs": [{"id": "b1"}]}))
    t.tool_result("toolu_d1", "real fan-out result")
    t.assistant_text("done")
    return t, a1, cut, t.write_into(cfg)


def test_offline_fork_explicit_config_dir_does_not_touch_environ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    cfg = tmp_path / "cfg"
    t, a1, cut, src = _dangling_session(cfg)
    env_before = dict(os.environ)
    parent_before = _sha(src)

    clean = F.fork_cli_session("branch", t.session_id, up_to_message_id=a1, config_dir=cfg, parent_label="S1")
    assert clean.path.parent == src.parent and clean.stubbed_calls == () and clean.stub_entry_uuid is None
    entries = F.read_chain_entries(clean.path)
    assert [e["type"] for e in entries] == ["user", "assistant"]
    assert all(e["sessionId"] == clean.session_id for e in entries)
    assert entries[-1]["forkedFrom"] == {"sessionId": t.session_id, "messageUuid": a1}

    stubbed = F.fork_cli_session("branch", t.session_id, up_to_message_id=cut, config_dir=cfg, parent_label="S1")
    entries = F.read_chain_entries(stubbed.path)
    assert [c.tool_use_id for c in stubbed.stubbed_calls] == ["toolu_d1"]
    assert entries[-1]["uuid"] == stubbed.stub_entry_uuid
    assert entries[-1]["parentUuid"] == entries[-2]["uuid"] and entries[-2]["type"] == "assistant"
    body = entries[-1]["message"]["content"][0]["content"]
    assert body.startswith(F.STUB_MARKER) and "S1" in body
    assert "real fan-out result" not in json.dumps(entries)

    assert _sha(src) == parent_before
    assert dict(os.environ) == env_before


def test_fork_cli_session_mode_guards_and_cleanup(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    t, _a1, cut, src = _dangling_session(cfg)
    with pytest.raises(ValueError):
        F.fork_cli_session("context", t.session_id, config_dir=cfg)
    with pytest.raises(ValueError):  # delegation needs the caller-authored coordinator stub
        F.fork_cli_session("delegation", t.session_id, up_to_message_id=cut, config_dir=cfg)
    with pytest.raises(F.ForkError):  # an override must name a call that dangles at the cut
        F.fork_cli_session(
            "delegation", t.session_id, up_to_message_id=cut, config_dir=cfg, stub_overrides={"nope": "x"}
        )
    assert sorted(p.name for p in src.parent.iterdir()) == [src.name]  # the failed fork left no file

    d = F.fork_cli_session(
        "delegation", t.session_id, up_to_message_id=cut, config_dir=cfg, stub_overrides={"toolu_d1": "COORD STUB"}
    )
    assert F.read_chain_entries(d.path)[-1]["message"]["content"][0]["content"] == "COORD STUB"


def test_locate_session_file_missing(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        F.locate_session_file("00000000-0000-4000-8000-000000000000", config_dir=tmp_path)


def test_legacy_fork_state_keys_are_ignored_by_readers() -> None:
    """Rows written before LEDGER_ONLY.md carry memo_ref/brief_ref/dropped; readers ignore them."""
    legacy = {
        "v": F.FORK_STATE_VERSION,
        "mode": "branch",
        "source_session_id": "S1",
        "child_stubs": [{"kind": "delegation", "child_session_id": "c1", "status_at_fork": "completed"}],
        "memo_ref": {"root_session_id": "S1", "memo_id": "m1", "revision": 7, "access": "read_only"},
        "brief_ref": {"session_id": "S1", "brief_id": "b1", "revision": 3, "access": "read_only"},
        "dropped": {"pending_ask_user": True},
    }
    notice = F.fork_children_notice(legacy)
    assert notice.startswith(F.STUB_MARKER) and "c1" in notice and "S1" in notice
