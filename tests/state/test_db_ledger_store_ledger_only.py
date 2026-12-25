"""StateDB side of LEDGER_ONLY.md section 4.4 that the fold tests do not already pin.

Covers: the truncated view's fold-group closure, a superseded group MEMBER (allowed; it stays in its
group), the user write path refusing a ``group`` kind, the source loader's dropped ``artifact`` family
and its ``ledger``-only tool exclusion. Runs on the sqlite harness (``state/ledger_support.py``).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from state.ledger_support import add_message, add_session, add_tool_audit, make_sqlite_state_db

from scigent.state.db import StateDB
from scigent.state.session_ledger import LedgerError, LedgerNodeCreate, fold_members, plan_ledger_folds


@pytest.fixture
def db() -> Iterator[StateDB]:
    state_db = make_sqlite_state_db()
    add_session(state_db, "s1")
    yield state_db
    state_db._engine.dispose()  # type: ignore[attr-defined]


def _req(title: str, *, kind: str = "goal", **kw: Any) -> LedgerNodeCreate:
    return LedgerNodeCreate(kind=kind, title=title, source_kind=kw.pop("source_kind", "turn"), **kw)  # type: ignore[arg-type]


def _folded_goal(db: StateDB, count: int = 23) -> tuple[Any, list[Any], Any]:
    goal = db.add_ledger_node("s1", _req("Find the driver", source_kind="user", anchor_message_id=1))
    results = [
        db.add_ledger_node(
            "s1",
            _req(
                "run_python succeeded",
                kind="result",
                parent_id=goal.node_id,
                source_kind="tool",
                source_ref=f"tool_audit:{i}",
            ),
        )
        for i in range(count)
    ]
    assert db.apply_ledger_folds("s1", plan_ledger_folds) > 0
    group = next(n for n in db.get_ledger_view("s1").nodes if n.kind == "group")
    return goal, results, group


def test_truncated_view_keeps_the_fold_group_of_every_kept_member(db: StateDB) -> None:
    goal, results, group = _folded_goal(db)
    # The group's seq is the newest of all; keep only the oldest-member side by asking for a window
    # that contains a folded member but (after the newest-N cut) would not otherwise contain its group.
    newest_member = results[19]
    assert newest_member.node_id in {m.node_id for m in fold_members(db.get_ledger_view("s1"), group.node_id)}
    view = db.get_ledger_view("s1", limit=2)
    ids = {n.node_id for n in view.nodes}
    assert view.truncated
    # Every listed node's parent AND fold group are listed too (closure), so the graph stays drawable.
    for node in view.nodes:
        assert node.parent_id is None or node.parent_id in ids
        assert node.folded_into is None or node.folded_into in ids
    assert group.node_id in ids and goal.node_id in ids


def test_superseding_a_member_is_allowed_and_it_stays_folded(db: StateDB) -> None:
    _goal, results, group = _folded_goal(db)
    member = results[0]
    replacement = db.supersede_ledger_node("s1", member.node_id, _req("run_python failed", kind="result"))
    old = db.get_ledger_node("s1", member.node_id)
    assert old is not None and old.status == "superseded" and old.folded_into == group.node_id
    assert replacement.folded_into is None  # the replacement is a new node, not auto-folded


def test_user_write_path_refuses_a_group_kind(db: StateDB) -> None:
    with pytest.raises(LedgerError) as err:
        db.add_user_ledger_node("s1", title="my group", kind="group")
    assert err.value.code == "invalid_request"


def test_update_title_on_a_non_group_does_not_pin(db: StateDB) -> None:
    goal = db.add_ledger_node("s1", _req("Goal"))
    renamed = db.update_ledger_node("s1", goal.node_id, title="Sharper goal")
    assert renamed.title == "Sharper goal" and renamed.title_pinned is False


def test_sources_have_no_artifact_family_and_exclude_only_the_ledger_tool(db: StateDB) -> None:
    assert StateDB._LEDGER_SOURCE_EXCLUDED_TOOLS == ("ledger",)
    add_message(db, "s1", role="user", turn_id=1, text="find the driver")
    add_tool_audit(db, "s1", tool_name="ledger", turn_id=1)
    run = add_tool_audit(db, "s1", tool_name="run_python", turn_id=1)
    sources = db.load_session_ledger_sources("s1")
    families = {row["source_kind"] for row in sources}
    assert "artifact" not in families
    tool_refs = {row["source_ref"] for row in sources if row["source_kind"] == "tool_audit"}
    assert tool_refs == {f"tool_audit:{run}"}  # the ledger tool's own audit row never echoes back
