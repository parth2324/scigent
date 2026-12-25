"""Project-memory standing (pin + reinforcement) and the L5 prompt layer filled from it.

Decision: docs/plans/DECISIONS_2026-12-24.md, "No wrap-up; project memory in the prompt". The store
runs on the sqlite StateDB harness from ``ledger_support.py`` plus the ``project_memory`` table.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from state.ledger_support import make_sqlite_state_db

from scigent.memory import snapshot as snapshot_mod
from scigent.memory.snapshot import MemorySnapshot, build_snapshot, render_project_memory
from scigent.state.db import StateDB
from scigent.state.models import Base


@pytest.fixture
def db() -> StateDB:
    state = make_sqlite_state_db()
    Base.metadata.tables["project_memory"].create(state._engine)  # type: ignore[attr-defined]
    return state


def _row(db: StateDB, fact_id: int) -> dict:
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        return dict(
            conn.execute(
                sa.text("SELECT content, pinned, reinforcement_count, updated_at FROM project_memory WHERE id = :i"),
                {"i": fact_id},
            )
            .mappings()
            .one()
        )


def _set(db: StateDB, fact_id: int, **cols: object) -> None:
    assignments = ", ".join(f"{k} = :{k}" for k in cols)
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        conn.execute(sa.text(f"UPDATE project_memory SET {assignments} WHERE id = :fid"), {**cols, "fid": fact_id})


def _admitted_add(db: StateDB, content: str) -> tuple[int, bool]:
    return db.get_or_create_project_memory_admitted(content, caller_session_id="s1", source_child_session_ids=[])


# ---- reinforcement -------------------------------------------------------------------------------


def test_a_new_fact_is_unpinned_and_unreinforced(db: StateDB) -> None:
    fid, created = _admitted_add(db, "uses polars")
    assert created
    row = _row(db, fid)
    assert not row["pinned"] and row["reinforcement_count"] == 0


def test_a_duplicate_add_through_the_memory_api_reinforces_and_refreshes(db: StateDB) -> None:
    fid, _ = _admitted_add(db, "uses polars")
    _set(db, fid, updated_at="2000-01-01 00:00:00")
    again, created = _admitted_add(db, "  uses   polars ")  # same normalized content → same content hash
    assert (again, created) == (fid, False)
    row = _row(db, fid)
    assert row["reinforcement_count"] == 1 and str(row["updated_at"]) > "2000-01-01 00:00:00"
    _admitted_add(db, "uses polars")
    assert _row(db, fid)["reinforcement_count"] == 2


def test_writers_outside_the_memory_api_do_not_reinforce(db: StateDB) -> None:
    fid = db.add_project_memory(content="uses polars")
    assert db.add_project_memory(content="uses polars") == fid  # public get-or-create (dedup read)
    with db._session() as session:  # type: ignore[attr-defined]
        # the checkpoint writer's path re-extracting the same fact
        assert StateDB._get_or_create_project_memory_in_conn(
            session, content="uses polars", user_id_int=1, project_id_int=1
        ) == (fid, False)
    assert db.update_project_memory(fid, content="uses polars 1.x")  # the data browser's edit
    assert _row(db, fid)["reinforcement_count"] == 0


def test_a_supersede_through_the_memory_api_reinforces(db: StateDB) -> None:
    fid, _ = _admitted_add(db, "uses pandas")
    assert db.update_project_memory_admitted(
        fid, caller_session_id="s1", source_child_session_ids=[], content="uses polars"
    )
    row = _row(db, fid)
    assert row["content"] == "uses polars" and row["reinforcement_count"] == 1
    # a metadata-only update is not a supersede
    assert db.update_project_memory_admitted(fid, caller_session_id="s1", source_child_session_ids=[], category="x")
    assert _row(db, fid)["reinforcement_count"] == 1


# ---- pin / unpin ---------------------------------------------------------------------------------


def test_pin_and_unpin_flip_only_the_flag(db: StateDB) -> None:
    fid, _ = _admitted_add(db, "uses polars")
    _set(db, fid, updated_at="2000-01-01 00:00:00")
    assert db.set_project_memory_pinned(fid, pinned=True)
    row = _row(db, fid)
    assert row["pinned"] and row["reinforcement_count"] == 0 and str(row["updated_at"]) == "2000-01-01 00:00:00"
    assert db.set_project_memory_pinned(fid, pinned=False)
    assert not _row(db, fid)["pinned"]
    assert not db.set_project_memory_pinned(9999, pinned=True)


@pytest.fixture
def tool(db: StateDB, monkeypatch: pytest.MonkeyPatch):
    from scigent.bio_tools import memory as memory_mod

    monkeypatch.setattr(memory_mod, "get_state_db", lambda: db)
    monkeypatch.setattr(memory_mod, "get_profile", lambda: SimpleNamespace(user_id_int=1, project_id_int=1))
    monkeypatch.setattr(memory_mod, "get_active_session_id", lambda: "s1")
    return lambda **args: json.loads(memory_mod.memory(args))


def test_memory_tool_pin_and_unpin(db: StateDB, tool) -> None:
    added = tool(action="add", content="uses polars")
    assert added == {"ok": True, "id": "[p1]", "deduped": False}
    assert tool(action="pin", id="[p1]") == {"ok": True, "id": "[p1]", "action": "pin", "pinned": True}
    assert _row(db, 1)["pinned"]
    listed = tool(action="list", scope="project")["results"]
    assert listed == [{"content": "[p1] uses polars", "category": "general", "scope": "project", "pinned": True}]
    assert tool(action="unpin", id="[p1]") == {"ok": True, "id": "[p1]", "action": "unpin", "pinned": False}
    assert not _row(db, 1)["pinned"]
    assert "pinned" not in tool(action="list", scope="project")["results"][0]


def test_memory_tool_pin_refusals(db: StateDB, tool) -> None:
    tool(action="add", content="uses polars")
    assert tool(action="pin", id="[p9]")["error"] == "no fact [p9] visible in this project"
    assert tool(action="pin")["ok"] is False  # no id
    assert tool(action="pin", id="[u1]", scope="user")["error"] == "pin applies to project facts only (scope='project')"
    assert not _row(db, 1)["pinned"]


def test_memory_tool_add_and_supersede_reinforce(db: StateDB, tool) -> None:
    tool(action="add", content="uses pandas")
    assert tool(action="add", content="uses pandas") == {"ok": True, "id": "[p1]", "deduped": True}
    assert tool(action="supersede", id="[p1]", content="uses polars")["ok"] is True
    assert _row(db, 1)["reinforcement_count"] == 2


# ---- L5 selection and rendering ------------------------------------------------------------------


def _seed_standing(db: StateDB) -> dict[str, int]:
    """Seven facts with explicit standing and timestamps (ids are insertion order)."""
    spec = {
        # name: (pinned, reinforcement_count, updated_at)
        "pin_old": (True, 5, "2026-01-01 00:00:00"),
        "pin_new": (True, 0, "2026-03-01 00:00:00"),
        "r3": (False, 3, "2026-01-02 00:00:00"),
        "r1_old": (False, 1, "2026-01-03 00:00:00"),
        "r1_new": (False, 1, "2026-02-03 00:00:00"),
        "plain_old": (False, 0, "2026-01-04 00:00:00"),
        "plain_new": (False, 0, "2026-04-04 00:00:00"),
    }
    ids = {}
    for name, (pinned, count, ts) in spec.items():
        ids[name] = db.add_project_memory(content=f"fact {name}")
        _set(db, ids[name], pinned=pinned, reinforcement_count=count, updated_at=ts)
    return ids


def test_selection_order_is_pinned_then_reinforced_then_recent(db: StateDB) -> None:
    ids = _seed_standing(db)
    rows = db.list_project_memory_by_standing(user_id_int=1, project_id_int=1)
    by_id = {v: k for k, v in ids.items()}
    # pinned newest-first (reinforcement does not reorder pinned facts), then by count, newest-first within a count
    assert [by_id[r["id"]] for r in rows] == ["pin_new", "pin_old", "r3", "r1_new", "r1_old", "plain_new", "plain_old"]
    assert len(db.list_project_memory_by_standing(user_id_int=1, project_id_int=1, limit=2)) == 2


def test_selection_is_partition_scoped(db: StateDB) -> None:
    db.add_project_memory(content="mine")
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        conn.execute(sa.text("INSERT INTO users(id, name) VALUES (2, 'other')"))
        conn.execute(sa.text("INSERT INTO projects(id, user_id, name, is_default) VALUES (2, 2, 'default', 1)"))
    db.add_project_memory(content="theirs", user_id_int=2, project_id_int=2)
    assert [r["content"] for r in db.list_project_memory_by_standing(user_id_int=1, project_id_int=1)] == ["mine"]


def test_render_is_compact_with_handles_and_a_pin_mark() -> None:
    rows = [{"id": 4, "content": "keep raw data read-only", "pinned": True}, {"id": 2, "content": "uses polars"}]
    assert render_project_memory(rows) == "- [p4] keep raw data read-only (pinned)\n- [p2] uses polars"


def test_render_stops_at_the_token_budget_in_selection_order() -> None:
    from scigent.kernel.compression import estimate_tokens

    rows = [{"id": i, "content": "x" * 70} for i in range(1, 200)]  # ~20 tokens a line
    out = render_project_memory(rows, budget_tokens=100)
    lines = out.splitlines()
    assert lines and lines[0].startswith("- [p1] ")
    assert [line.split()[1] for line in lines] == [f"[p{i}]" for i in range(1, len(lines) + 1)]  # a prefix, in order
    assert estimate_tokens([{"content": out}]) <= 100
    next_line = f"- [p{len(lines) + 1}] {'x' * 70}"
    assert estimate_tokens([{"content": out + "\n" + next_line}]) > 100
    # the default budget is about 2k tokens
    full = render_project_memory(rows)
    assert 1900 <= estimate_tokens([{"content": full}]) <= snapshot_mod.PROJECT_MEMORY_BUDGET_TOKENS == 2000


def test_render_of_no_facts_is_empty() -> None:
    assert render_project_memory([]) == ""


def test_snapshot_l5_comes_from_the_database_in_standing_order(db: StateDB, tmp_path) -> None:
    from scigent.config import ScigentConfig

    ids = _seed_standing(db)
    cfg = ScigentConfig.from_env()
    snap = build_snapshot(persona="scigent_host", config=cfg, user_id="local", project_id="default", state_db=db)
    lines = snap.project_memory.splitlines()
    assert lines[0] == f"- [p{ids['pin_new']}] fact pin_new (pinned)"
    assert lines[2] == f"- [p{ids['r3']}] fact r3"
    assert lines[-1] == f"- [p{ids['plain_old']}] fact plain_old"
    # no memory.md is read any more
    assert not hasattr(cfg, "project_memory_path")


def test_snapshot_l5_empty_case_renders_the_placeholder(db: StateDB) -> None:
    from scigent.config import ScigentConfig
    from scigent.kernel import prompt_assembly as pa

    snap = build_snapshot(persona="scigent_host", config=ScigentConfig.from_env(), state_db=db)
    assert snap.project_memory == ""
    inputs = pa.PromptLayerInputs(
        soul_md="soul",
        identity="id",
        persona_manual_parts=(),
        reference_cards="",
        findings_digest="",
        user_md_block="",
        project_memory=snap.project_memory,
        skills_list="",
        catalog_md="",
        persona_catalog_md="",
        system_prompt_extras="",
        l9_reminders="",
        session_id="s",
        active_agent_id="a",
        role="r",
        capability_status="c",
    )
    assert "## L5 — Project memory\n(no project memory yet)\n" in pa.compose_system_prompt(inputs).static


def test_snapshot_l5_degrades_to_empty_when_the_store_fails(db: StateDB, monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.config import ScigentConfig

    def boom(**_kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "list_project_memory_by_standing", boom)
    snap = build_snapshot(persona="scigent_host", config=ScigentConfig.from_env(), state_db=db)
    assert snap.project_memory == ""


def test_an_old_serialized_snapshot_still_loads() -> None:
    old = {"reference_cards": "", "project_memory": "# memory.md text", "findings_digest": "", "project_context": ""}
    assert MemorySnapshot(**old).project_memory == "# memory.md text"
