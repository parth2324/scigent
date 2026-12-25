"""StateDB session-ledger store: CRUD, parent-graph integrity, fork copy, sources, user path, tool.

Runs on the sqlite harness in ``state/ledger_support.py`` (see its docstring for what that cannot
prove). Contract: ``scigent/state/SESSION_LEDGER.md`` sections 1-2 and ``LEDGER_ONLY.md`` section 4
(folding: ``apply_ledger_folds`` and the group rules of the store and the tool).
"""

from __future__ import annotations

import random
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from state.ledger_support import add_message, add_session, add_tool_audit, make_sqlite_state_db

import scigent.state.db as db_module
from scigent.state.db import StateDB
from scigent.state.session_ledger import (
    LEDGER_NODE_ID_RE,
    MAX_LEDGER_DEPTH,
    LedgerAnchor,
    LedgerError,
    LedgerNodeCreate,
    fold_members,
    ledger_share_snapshot,
    plan_ledger_folds,
    render_ledger,
    top_level_nodes,
)


@pytest.fixture
def db() -> Iterator[StateDB]:
    state_db = make_sqlite_state_db()
    add_session(state_db, "s1")
    add_session(state_db, "s2")
    yield state_db
    state_db._engine.dispose()  # type: ignore[attr-defined]


def _req(title: str = "Goal", *, kind: str = "goal", **kw: Any) -> LedgerNodeCreate:
    return LedgerNodeCreate(kind=kind, title=title, source_kind=kw.pop("source_kind", "turn"), **kw)  # type: ignore[arg-type]


# ---------------------------------------------------------------- existence by construction


def test_every_session_has_an_empty_ledger_without_a_creation_call(db: StateDB) -> None:
    view = db.get_ledger_view("s1")
    assert view.session_id == "s1" and view.revision == 0 and view.nodes == () and view.total == 0
    assert db.get_ledger_revision("s2") == 0
    assert db.get_ledger_active_total("s1") == 0


def test_unknown_session_raises_keyerror(db: StateDB) -> None:
    with pytest.raises(KeyError):
        db.get_ledger_view("nope")
    with pytest.raises(KeyError):
        db.get_ledger_revision("nope")
    with pytest.raises(KeyError):
        db.add_ledger_node("nope", _req())


# ---------------------------------------------------------------- CRUD


def test_add_mints_ids_bumps_revision_and_stores_anchor(db: StateDB) -> None:
    goal = db.add_ledger_node(
        "s1", _req("Find the driver", anchor_turn_id=3, anchor_message_id=41, anchor_message_uuid="u-41")
    )
    assert LEDGER_NODE_ID_RE.fullmatch(goal.node_id)
    assert goal.status == "active" and goal.parent_id is None and goal.kind == "goal"
    assert goal.anchor == LedgerAnchor(session_id="s1", turn_id=3, message_id=41, message_uuid="u-41")
    assert goal.created_at.endswith("+00:00") and goal.updated_at == goal.created_at
    child = db.add_ledger_node("s1", _req("Use batch-corrected data", kind="decision", parent_id=goal.node_id))
    assert child.parent_id == goal.node_id and child.seq > goal.seq
    view = db.get_ledger_view("s1")
    assert view.revision == 2 and view.total == 2 and view.active_total == 2 and not view.truncated
    assert [n.node_id for n in view.nodes] == [goal.node_id, child.node_id]
    assert db.get_ledger_node("s1", child.node_id) == child
    assert db.get_ledger_node("s2", child.node_id) is None  # ids are per-session
    assert db.get_ledger_view("s2").revision == 0


def test_view_limit_keeps_the_newest_nodes(db: StateDB) -> None:
    for i in range(4):
        db.add_ledger_node("s1", _req(f"n{i}", kind="note"))
    view = db.get_ledger_view("s1", limit=2)
    assert view.total == 4 and len(view.nodes) == 2 and view.truncated
    assert [n.title for n in view.nodes] == ["n2", "n3"]
    with pytest.raises(ValueError):
        db.get_ledger_view("s1", limit=0)


def test_view_limit_keeps_ancestors_of_the_newest_nodes(db: StateDB) -> None:
    root = db.add_ledger_node("s1", _req("old goal"))
    mid = db.add_ledger_node("s1", _req("old decision", kind="decision", parent_id=root.node_id))
    for i in range(5):
        db.add_ledger_node("s1", _req(f"filler {i}", kind="note"))
    leaf = db.add_ledger_node("s1", _req("new fact", kind="fact", parent_id=mid.node_id))
    view = db.get_ledger_view("s1", limit=1)
    assert [n.node_id for n in view.nodes] == [root.node_id, mid.node_id, leaf.node_id]  # seq order
    assert view.truncated and view.total == 8


def test_view_over_1000_nodes_shows_the_newest_goal_and_its_results(db: StateDB) -> None:
    from scigent.kernel.session_ledger import _existing_goals

    old_goal = db.add_ledger_node("s1", _req("first ask", anchor_turn_id=1))
    for i in range(1100):
        db.add_ledger_node("s1", _req(f"r{i}", kind="result", parent_id=old_goal.node_id, source_kind="tool"))
    new_goal = db.add_ledger_node("s1", _req("latest ask", anchor_turn_id=2))
    newest = db.add_ledger_node("s1", _req("newest result", kind="result", parent_id=new_goal.node_id))
    view = db.get_ledger_view("s1")
    ids = [n.node_id for n in view.nodes]
    assert view.truncated and new_goal.node_id in ids and newest.node_id in ids
    assert old_goal.node_id in ids  # kept as the ancestor of the newest results
    by_turn, latest = _existing_goals(db, "s1")
    assert latest is not None and latest.node_id == new_goal.node_id
    assert by_turn[2].node_id == new_goal.node_id and by_turn[1].node_id == old_goal.node_id


def test_source_ref_makes_writes_idempotent(db: StateDB) -> None:
    first = db.add_ledger_node("s1", _req("Ask", source_kind="user", source_ref="message:7"))
    again = db.add_ledger_node("s1", _req("Different title", source_kind="user", source_ref="message:7"))
    assert again == first
    assert db.get_ledger_revision("s1") == 1  # the duplicate wrote nothing
    # Same ref under another source_kind or session is a different key.
    other_kind = db.add_ledger_node("s1", _req("Ask", source_kind="tool", source_ref="message:7"))
    other_session = db.add_ledger_node("s2", _req("Ask", source_kind="user", source_ref="message:7"))
    assert other_kind.node_id != first.node_id and other_session.anchor.session_id == "s2"
    # NULL refs never collide.
    a = db.add_ledger_node("s1", _req("free 1"))
    b = db.add_ledger_node("s1", _req("free 2"))
    assert a.node_id != b.node_id


def test_update_title_detail_status(db: StateDB) -> None:
    node = db.add_ledger_node("s1", _req("Old"))
    updated = db.update_ledger_node("s1", node.node_id, title="  New   title ", detail="more")
    assert updated.title == "New title" and updated.detail == "more" and updated.seq == node.seq
    assert db.get_ledger_revision("s1") == 2
    resolved = db.set_ledger_node_status("s1", node.node_id, "resolved")
    assert resolved.status == "resolved" and db.get_ledger_active_total("s1") == 0
    # A no-op does not bump.
    same = db.update_ledger_node("s1", node.node_id, status="resolved")
    assert same == resolved and db.get_ledger_revision("s1") == 3
    reopened = db.update_ledger_node("s1", node.node_id, status="active")
    assert reopened.status == "active"


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"status": "superseded"}, "invalid_status"),
        ({"status": "bogus"}, "invalid_status"),
        ({"title": "   "}, "invalid_request"),
        ({"title": "x" * 201}, "invalid_request"),
        ({"detail": "x" * 8001}, "invalid_request"),
    ],
)
def test_update_refusals(db: StateDB, kwargs: dict[str, Any], code: str) -> None:
    node = db.add_ledger_node("s1", _req())
    with pytest.raises(LedgerError) as exc:
        db.update_ledger_node("s1", node.node_id, **kwargs)
    assert exc.value.code == code


def test_update_unknown_node(db: StateDB) -> None:
    with pytest.raises(LedgerError) as exc:
        db.update_ledger_node("s1", "0123456789", title="x")
    assert exc.value.code == "unknown_node"


def test_supersede_replaces_under_same_parent_atomically(db: StateDB) -> None:
    goal = db.add_ledger_node("s1", _req("Goal"))
    fact = db.add_ledger_node("s1", _req("v1", kind="fact", parent_id=goal.node_id, detail="old"))
    new = db.supersede_ledger_node("s1", fact.node_id, _req("v2", kind="fact", detail="new"))
    assert new.parent_id == goal.node_id and new.status == "active"
    old = db.get_ledger_node("s1", fact.node_id)
    assert old is not None and old.status == "superseded" and old.superseded_by == new.node_id
    view = db.get_ledger_view("s1")
    assert view.total == 3 and view.active_total == 2 and view.revision == 3
    # Superseded nodes are immutable and cannot be superseded twice.
    with pytest.raises(LedgerError) as exc:
        db.update_ledger_node("s1", fact.node_id, title="again")
    assert exc.value.code == "node_superseded"
    with pytest.raises(LedgerError) as exc:
        db.supersede_ledger_node("s1", fact.node_id, _req("v3", kind="fact"))
    assert exc.value.code == "node_superseded"


def test_insert_as_superseded_is_refused(db: StateDB) -> None:
    with pytest.raises(LedgerError) as exc:
        db.add_ledger_node("s1", _req(status="superseded"))
    assert exc.value.code == "invalid_status"


# ---------------------------------------------------------------- parent-graph integrity


def test_parent_must_exist_in_the_same_session(db: StateDB) -> None:
    foreign = db.add_ledger_node("s2", _req("other session"))
    for parent in ("0123456789", foreign.node_id):
        with pytest.raises(LedgerError) as exc:
            db.add_ledger_node("s1", _req("child", parent_id=parent))
        assert exc.value.code == "unknown_parent"
    assert db.get_ledger_revision("s1") == 0


def test_depth_is_capped(db: StateDB) -> None:
    parent = None
    for depth in range(1, MAX_LEDGER_DEPTH + 1):
        parent = db.add_ledger_node("s1", _req(f"d{depth}", kind="note", parent_id=parent)).node_id
    with pytest.raises(LedgerError) as exc:
        db.add_ledger_node("s1", _req("too deep", kind="note", parent_id=parent))
    assert exc.value.code == "depth_exceeded"


def test_per_session_cap(db: StateDB, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db_module, "MAX_LEDGER_NODES_PER_SESSION", 2)
    db.add_ledger_node("s1", _req("a"))
    db.add_ledger_node("s1", _req("b"))
    with pytest.raises(LedgerError) as exc:
        db.add_ledger_node("s1", _req("c"))
    assert exc.value.code == "ledger_full"
    db.add_ledger_node("s2", _req("other sessions are unaffected"))


def test_db_constraints_enforce_same_session_parent_and_vocabulary(db: StateDB) -> None:
    """The composite FK, CHECKs and the partial unique index hold even for a raw writer."""
    goal = db.add_ledger_node("s1", _req("g"))
    insert = sa.text(
        "INSERT INTO session_ledger_nodes(session_id, node_id, parent_id, kind, status, title, detail, "
        "source_kind, source_ref, created_at, updated_at) VALUES (:sid, :nid, :pid, :kind, 'active', :title, '', "
        ":sk, :ref, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
    )
    base = {"sid": "s2", "nid": "aaaaaaaaaa", "pid": None, "kind": "note", "title": "t", "sk": "user", "ref": None}
    bad_rows = [
        {**base, "pid": goal.node_id},  # parent lives in s1: composite FK
        {**base, "kind": "evidence"},  # kind vocabulary
        {**base, "sk": "host"},  # source vocabulary
        {**base, "nid": "short"},  # node id shape
        {**base, "title": ""},  # title bounds
        {**base, "sid": "s1", "nid": goal.node_id},  # (session_id, node_id) unique
    ]
    for row in bad_rows:
        with pytest.raises(sa.exc.IntegrityError), db._engine.begin() as conn:  # type: ignore[attr-defined]
            conn.execute(insert, row)
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        conn.execute(insert, {**base, "ref": "k"})
    with pytest.raises(sa.exc.IntegrityError), db._engine.begin() as conn:  # type: ignore[attr-defined]
        conn.execute(insert, {**base, "nid": "bbbbbbbbbb", "ref": "k"})


def test_session_delete_cascades(db: StateDB) -> None:
    goal = db.add_ledger_node("s1", _req("g"))
    db.add_ledger_node("s1", _req("c", kind="note", parent_id=goal.node_id))
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        conn.execute(sa.text("DELETE FROM sessions WHERE id = 's1'"))
        assert conn.execute(sa.text("SELECT count(*) FROM session_ledger_nodes")).scalar_one() == 0


# ---------------------------------------------------------------- user write path


def test_user_node_anchors_to_latest_user_message(db: StateDB) -> None:
    add_session(db, "u1", last_turn_id=2)
    add_message(db, "u1", role="user", turn_id=1, text="first")
    second = add_message(db, "u1", role="user", turn_id=2, text="second")
    add_message(db, "u1", role="assistant", turn_id=2, text="reply")
    node = db.add_user_ledger_node("u1", title="Remember  this")
    assert node.source_kind == "user" and node.source_ref is None and node.kind == "note"
    assert node.title == "Remember this"
    assert (node.anchor.turn_id, node.anchor.message_id) == (2, second)
    assert db.latest_ledger_anchor("u1") == LedgerAnchor(session_id="u1", turn_id=2, message_id=second)


def test_user_child_inherits_parent_anchor(db: StateDB) -> None:
    parent = db.add_ledger_node("s1", _req("g", anchor_turn_id=4, anchor_message_id=9, anchor_message_uuid="u9"))
    child = db.add_user_ledger_node("s1", title="why?", kind="question", parent_id=parent.node_id)
    assert (child.anchor.turn_id, child.anchor.message_id, child.anchor.message_uuid) == (4, 9, "u9")
    with pytest.raises(LedgerError) as exc:
        db.add_user_ledger_node("s1", title="x", kind="evidence")
    assert exc.value.code == "invalid_request"
    with pytest.raises(LedgerError) as exc:
        db.add_user_ledger_node("s1", title="x", parent_id="0123456789")
    assert exc.value.code == "unknown_parent"


def test_user_node_without_messages_is_unanchored(db: StateDB) -> None:
    node = db.add_user_ledger_node("s1", title="note")
    assert node.anchor.turn_id is None and node.anchor.message_id is None


def test_user_node_written_mid_turn_anchors_to_the_running_turn(db: StateDB) -> None:
    # last_turn_id lags (written only by the end-of-turn persist); the running turn's user row is durable.
    add_session(db, "u2", last_turn_id=1)
    add_message(db, "u2", role="user", turn_id=1, text="first")
    add_message(db, "u2", role="assistant", turn_id=1, text="reply")
    current = add_message(db, "u2", role="user", turn_id=2, text="second ask")
    add_message(db, "u2", role="user", turn_id=2, text="tool result row")  # later user-role row, same turn
    node = db.add_user_ledger_node("u2", title="note mid-turn")
    assert (node.anchor.turn_id, node.anchor.message_id) == (2, current)


# ---------------------------------------------------------------- fork prefix copy


def test_fork_copy_takes_prefix_plus_ancestors(db: StateDB) -> None:
    add_session(db, "fork1")
    goal = db.add_ledger_node("s1", _req("g", anchor_message_id=20))  # after the cut, but an ancestor
    early = db.add_ledger_node("s1", _req("early", kind="fact", parent_id=goal.node_id, anchor_message_id=5))
    late = db.add_ledger_node("s1", _req("late", kind="fact", parent_id=goal.node_id, anchor_message_id=30))
    db.add_ledger_node("s1", _req("unanchored", kind="note"))
    replaced = db.add_ledger_node("s1", _req("old", kind="fact", anchor_message_id=6))
    db.supersede_ledger_node("s1", replaced.node_id, _req("new", kind="fact", anchor_message_id=40))
    db.update_ledger_node("s1", early.node_id, status="resolved")
    with db._session() as session:
        copied = db._copy_ledger_prefix_in_conn(session, src_session_id="s1", dst_session_id="fork1", max_message_id=10)
    view = db.get_ledger_view("fork1")
    ids = {n.node_id: n for n in view.nodes}
    assert copied == 3 and view.revision == 3
    assert set(ids) == {goal.node_id, early.node_id, replaced.node_id}
    assert late.node_id not in ids
    assert ids[early.node_id].status == "resolved"  # current status, not as-of-cut
    assert ids[early.node_id].parent_id == goal.node_id
    old = ids[replaced.node_id]
    # Superseded only AFTER the cut: copied as it stood at the cut (active), not hidden with no successor.
    assert old.status == "active" and old.superseded_by is None
    assert all(n.anchor.session_id == "fork1" for n in view.nodes)
    # The source is untouched; a later write in the fork continues from the copied revision.
    assert db.get_ledger_view("s1").total == 6
    db.add_ledger_node("fork1", _req("fork-only", kind="note"))
    assert db.get_ledger_revision("fork1") == 4 and db.get_ledger_view("s1").total == 6


def test_fork_copy_after_a_turn_with_tool_audits_copies_no_machine_nodes(db: StateDB) -> None:
    """Ledger v2: a user ask plus a tool audit write no goal or result node (delegations and tool calls
    live in the Subagents tab), so a fork cut at the end of that turn copies only authored nodes."""
    from scigent.kernel.session_ledger import record_session_ledger

    add_session(db, "a1", last_turn_id=0)
    add_session(db, "afork")
    ask = add_message(db, "a1", role="user", turn_id=3, text="Ask X")
    add_tool_audit(db, "a1", tool_name="run_python", turn_id=3)
    tail = add_message(db, "a1", role="assistant", turn_id=3, text="done")
    add_message(db, "a1", role="user", turn_id=4, text="Ask Y")
    add_tool_audit(db, "a1", tool_name="run_python", turn_id=4)
    record_session_ledger(db, "a1", stage="tool_batch")
    assert db.get_ledger_view("a1").nodes == ()
    note = db.add_ledger_node("a1", _req("kept", kind="note", anchor_turn_id=3, anchor_message_id=ask))
    with db._session() as session:
        copied = db._copy_ledger_prefix_in_conn(
            session, src_session_id="a1", dst_session_id="afork", max_message_id=tail
        )
    fork_nodes = db.get_ledger_view("afork").nodes
    assert copied == 1 and [n.title for n in fork_nodes] == [note.title]
    assert {n.anchor.turn_id for n in fork_nodes} == {3}


def test_fork_copy_keeps_turn_only_anchored_nodes_up_to_the_cut_turn(db: StateDB) -> None:
    add_session(db, "t1")
    add_session(db, "tfork")
    cut = add_message(db, "t1", role="user", turn_id=5, text="ask")
    early = db.add_ledger_node("t1", _req("legacy", kind="result", anchor_turn_id=5))
    late = db.add_ledger_node("t1", _req("later", kind="result", anchor_turn_id=6))
    with db._session() as session:
        db._copy_ledger_prefix_in_conn(session, src_session_id="t1", dst_session_id="tfork", max_message_id=cut)
    ids = {n.node_id for n in db.get_ledger_view("tfork").nodes}
    assert early.node_id in ids and late.node_id not in ids


def test_fork_copy_none_watermark_copies_all(db: StateDB) -> None:
    add_session(db, "fork2")
    db.add_ledger_node("s1", _req("a"))
    db.add_ledger_node("s1", _req("b", anchor_message_id=99))
    with db._session() as session:
        assert (
            db._copy_ledger_prefix_in_conn(session, src_session_id="s1", dst_session_id="fork2", max_message_id=None)
            == 2
        )
        assert (
            db._copy_ledger_prefix_in_conn(session, src_session_id="s2", dst_session_id="fork2", max_message_id=None)
            == 0
        )
    assert db.get_ledger_revision("fork2") == 2


# ---------------------------------------------------------------- recorder sources


def test_sources_are_session_keyed_and_skip_recorded_refs(db: StateDB) -> None:
    ask = add_message(db, "s1", role="user", turn_id=1, text="Is X driving Y?")
    add_message(db, "s1", role="assistant", turn_id=1, text="done")  # assistant rows are not sources
    audit = add_tool_audit(db, "s1", tool_name="run_script", turn_id=1)
    add_tool_audit(db, "s1", tool_name="ledger", turn_id=1)  # never echoes itself
    sources = db.load_session_ledger_sources("s1")
    assert [(s["source_kind"], s["source_ref"]) for s in sources] == [
        ("message", f"message:{ask}"),
        ("tool_audit", f"tool_audit:{audit}"),
    ]
    message = sources[0]
    assert message["source_id"] == message["source_ref"] and message["turn_id"] == 1
    assert message["message_id"] == ask and message["text"] == "Is X driving Y?"
    assert sources[1]["tool_name"] == "run_script" and sources[1]["effective_ok"] is True
    db.add_ledger_node("s1", _req("Is X driving Y?", source_kind="user", source_ref=f"message:{ask}"))
    assert [s["source_ref"] for s in db.load_session_ledger_sources("s1")] == [f"tool_audit:{audit}"]
    assert db.load_session_ledger_sources("s2") == []
    with pytest.raises(ValueError):
        db.load_session_ledger_sources("s1", limit=0)


# ---------------------------------------------------------------- the `ledger` agent tool


@pytest.fixture
def tool(db: StateDB, monkeypatch: pytest.MonkeyPatch) -> Any:
    from scigent.kernel.session_context import active_session_scope
    from scigent.tools import ledger_tools

    monkeypatch.setattr(ledger_tools, "get_state_db", lambda: db)
    with active_session_scope("s1"):
        yield ledger_tools.ledger


def test_tool_add_view_get_update_resolve_supersede(tool: Any, db: StateDB) -> None:
    goal = tool(op="add", kind="goal", title="Find the driver", detail="full question text")
    assert goal["ok"] is True
    gid = goal["node_id"]
    child = tool(op="add", kind="decision", title="Use corrected data", parent_id=gid)
    assert child["ok"] and child["node"]["parent_id"] == gid
    stored = db.get_ledger_node("s1", gid)
    assert stored is not None and stored.source_kind == "turn" and stored.source_ref is None

    view = tool(op="view")
    assert view["ok"] and view["revision"] == 2 and f"[goal {gid}] Find the driver" in view["ledger"]
    got = tool(op="get", node_id=gid)
    assert got["ok"] and "full question text" in got["node"] and got["node"].startswith("<ledger-ref ")

    assert tool(op="update", node_id=gid, title="Find the true driver")["node"]["title"] == "Find the true driver"
    assert tool(op="resolve", node_id=child["node_id"])["node"]["status"] == "resolved"
    sup = tool(op="supersede", node_id=child["node_id"], title="Use raw data")
    assert sup["ok"] and sup["superseded"] == child["node_id"] and sup["node"]["kind"] == "decision"
    assert sup["node"]["parent_id"] == gid
    assert db.get_ledger_node("s1", child["node_id"]).status == "superseded"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"op": "bogus"}, "invalid_op"),
        ({}, "invalid_op"),
        ({"op": "add", "kind": "goal"}, "missing_argument"),
        ({"op": "add", "kind": "evidence", "title": "x"}, "invalid_kind"),
        ({"op": "add", "kind": "group", "title": "x"}, "invalid_kind"),
        ({"op": "add", "kind": "note", "title": "x", "parent_id": "nothex"}, "invalid_node_id"),
        ({"op": "add", "kind": "note", "title": "x", "parent_id": "0123456789"}, "unknown_parent"),
        ({"op": "add", "kind": "note", "title": "x" * 201}, "invalid_request"),
        ({"op": "get", "node_id": "0123456789"}, "unknown_node"),
        ({"op": "update", "node_id": "0123456789"}, "missing_argument"),
        ({"op": "resolve", "node_id": "0123456789"}, "unknown_node"),
        ({"op": "supersede", "node_id": "0123456789", "title": "x"}, "unknown_node"),
        ({"op": "view", "extra": 1}, "unexpected_argument"),
    ],
)
def test_tool_refusals_are_typed(tool: Any, kwargs: dict[str, Any], code: str) -> None:
    result = tool(**kwargs)
    assert result["ok"] is False and result["error"] == code and result["hint"]


def test_tool_fails_closed_without_a_session(db: StateDB, monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.kernel.session_context import active_session_scope
    from scigent.tools import ledger_tools

    monkeypatch.setattr(ledger_tools, "get_state_db", lambda: db)
    with active_session_scope(""):
        assert ledger_tools.ledger(op="view")["error"] == "no_active_session"


def test_tool_uses_the_turn_anchor_when_bound(tool: Any, db: StateDB) -> None:
    from scigent.kernel import session_context

    setter = getattr(session_context, "ledger_anchor_scope", None)
    if setter is None:
        pytest.skip("anchor seam not present in this tree")
    with setter(LedgerAnchor(session_id="s1", turn_id=7, message_id=70, message_uuid=None)):
        node_id = tool(op="add", kind="note", title="anchored")["node_id"]
    node = db.get_ledger_node("s1", node_id)
    assert node is not None and (node.anchor.turn_id, node.anchor.message_id) == (7, 70)


def test_tool_writes_are_idempotent_per_transcript_call(tool: Any, db: StateDB) -> None:
    from scigent.kernel.session_context import active_tool_call_id

    with ledger_anchor_scope_or_skip(LedgerAnchor(session_id="s1", turn_id=7, message_id=70)):
        token = active_tool_call_id.set("toolu_1")
        try:
            first = tool(op="add", kind="note", title="once")
            retry = tool(op="add", kind="note", title="once")
        finally:
            active_tool_call_id.reset(token)
        token = active_tool_call_id.set("toolu_2")
        try:
            sup = tool(op="supersede", node_id=first["node_id"], title="twice")
            sup_retry = tool(op="supersede", node_id=first["node_id"], title="twice")
        finally:
            active_tool_call_id.reset(token)
    assert first["node_id"] == retry["node_id"]
    node = db.get_ledger_node("s1", first["node_id"])
    assert node is not None and node.source_ref == "turn:7/call:toolu_1"
    assert sup["ok"] and sup_retry["ok"] and sup["node_id"] == sup_retry["node_id"]
    assert db.get_ledger_view("s1").total == 2


def ledger_anchor_scope_or_skip(anchor: LedgerAnchor) -> Any:
    from scigent.kernel.session_context import ledger_anchor_scope

    return ledger_anchor_scope(anchor)


def test_tool_manifest_is_volatile_and_always_available() -> None:
    from scigent.tools.registry import _FORCED_VOLATILE_IMPLS, ToolsRegistry

    assert "scigent.tools.ledger_tools:ledger" in _FORCED_VOLATILE_IMPLS
    manifest = ToolsRegistry().get("ledger")
    assert manifest is not None and manifest.volatile and manifest.always_available
    assert manifest.category == "meta" and manifest.impl == "scigent.tools.ledger_tools:ledger"


# ---------------------------------------------------------------- folding (LEDGER_ONLY.md 4.4)

_needs_fold_store = pytest.mark.skipif(
    not hasattr(StateDB, "apply_ledger_folds"), reason="store fold primitives land with backend-memo-brief"
)


def _goal_with_tool_results(db: StateDB, session_id: str = "s1", count: int = 23) -> tuple[Any, list[Any]]:
    goal = db.add_ledger_node(session_id, _req("Find the driver", source_kind="user", anchor_message_id=1))
    results = [
        db.add_ledger_node(
            session_id,
            _req(
                f"{'run_python' if i % 2 else 'read_file'} succeeded",
                kind="result",
                parent_id=goal.node_id,
                source_kind="tool",
                source_ref=f"tool_audit:{i}",
                anchor_turn_id=1,
                anchor_message_id=10 + i,
            ),
        )
        for i in range(count)
    ]
    return goal, results


@_needs_fold_store
def test_apply_folds_creates_a_group_once_and_is_idempotent(db: StateDB) -> None:
    goal, results = _goal_with_tool_results(db)
    before = db.get_ledger_revision("s1")
    revision = db.apply_ledger_folds("s1", plan_ledger_folds)
    assert revision == before + 1 == db.get_ledger_revision("s1")
    view = db.get_ledger_view("s1")
    (group,) = [n for n in view.nodes if n.kind == "group"]
    assert group.source_kind == "fold" and group.source_ref == f"fold:leaf:{goal.node_id}"
    assert group.parent_id == goal.node_id and group.folded_into is None and not group.title_pinned
    members = fold_members(view, group.node_id)
    assert [m.node_id for m in members] == [r.node_id for r in results[:20]]
    assert all(m.parent_id == goal.node_id for m in members)  # never reparented
    assert group.anchor.message_id == results[0].anchor.message_id  # the first member's anchor
    assert view.total == len(results) + 2  # nothing deleted
    assert len(top_level_nodes(view)) == 1 + 1 + 3
    assert db.apply_ledger_folds("s1", plan_ledger_folds) == 0
    assert db.get_ledger_revision("s1") == revision


@_needs_fold_store
def test_store_refuses_authored_groups_and_superseding_a_group(db: StateDB) -> None:
    goal, _results = _goal_with_tool_results(db)
    with pytest.raises(LedgerError) as kind_err:
        db.add_ledger_node("s1", _req("g", kind="group"))
    with pytest.raises(LedgerError) as source_err:
        db.add_ledger_node("s1", _req("g", kind="note", source_kind="fold"))
    assert kind_err.value.code == source_err.value.code == "invalid_request"
    db.apply_ledger_folds("s1", plan_ledger_folds)
    group = next(n for n in db.get_ledger_view("s1").nodes if n.kind == "group")
    with pytest.raises(LedgerError) as sup_err:
        db.supersede_ledger_node("s1", group.node_id, _req("replacement", kind="note"))
    assert sup_err.value.code == "invalid_request"


@_needs_fold_store
def test_retitled_group_is_pinned_and_later_passes_keep_the_title(db: StateDB) -> None:
    goal, _results = _goal_with_tool_results(db)
    db.apply_ledger_folds("s1", plan_ledger_folds)
    group = next(n for n in db.get_ledger_view("s1").nodes if n.kind == "group")
    renamed = db.update_ledger_node("s1", group.node_id, title="Exploratory runs")
    assert renamed.title_pinned and renamed.title == "Exploratory runs"
    # More results arrive under the goal; the trigger still holds (24+ visible with high fan-out).
    for i in range(30):
        db.add_ledger_node(
            "s1",
            _req(
                "plot succeeded",
                kind="result",
                parent_id=goal.node_id,
                source_kind="tool",
                source_ref=f"tool_audit:{100 + i}",
            ),
        )
    db.apply_ledger_folds("s1", plan_ledger_folds)
    view = db.get_ledger_view("s1")
    stored = next(n for n in view.nodes if n.node_id == group.node_id)
    assert stored.title == "Exploratory runs" and len(fold_members(view, group.node_id)) == 50
    assert "plot: 27 (0 failed)" in stored.detail  # refreshed under a pinned title (3 newest stay out)


@_needs_fold_store
def test_existing_source_refs(db: StateDB) -> None:
    db.add_ledger_node("s1", _req("a.png", kind="artifact", source_kind="file", source_ref="file:a.png"))
    assert db.ledger_existing_source_refs("s1", "file", ["file:a.png", "file:b.png"]) == {"file:a.png"}
    assert db.ledger_existing_source_refs("s1", "tool", ["file:a.png"]) == set()
    assert db.ledger_existing_source_refs("s2", "file", ["file:a.png"]) == set()


@_needs_fold_store
def test_fork_copy_carries_groups_with_their_members(db: StateDB) -> None:
    add_session(db, "fork3")
    _goal, _results = _goal_with_tool_results(db)
    db.apply_ledger_folds("s1", plan_ledger_folds)
    with db._session() as session:
        db._copy_ledger_prefix_in_conn(session, src_session_id="s1", dst_session_id="fork3", max_message_id=15)
    view = db.get_ledger_view("fork3")
    (group,) = [n for n in view.nodes if n.kind == "group"]
    members = fold_members(view, group.node_id)
    assert [m.anchor.message_id for m in members] == [10, 11, 12, 13, 14, 15]


@_needs_fold_store
def test_tool_get_lists_group_members_update_pins_and_supersede_is_refused(tool: Any, db: StateDB) -> None:
    _goal, results = _goal_with_tool_results(db)
    db.apply_ledger_folds("s1", plan_ledger_folds)
    group = next(n for n in db.get_ledger_view("s1").nodes if n.kind == "group")
    view = tool(op="view")
    # Ledger v2: a legacy tool-step group is graph-hidden in the view, but stays addressable by id.
    assert f"[group {group.node_id}]" not in view["ledger"]
    got = tool(op="get", node_id=group.node_id)
    assert got["ok"] and got["members"] == [r.node_id for r in results[:20]]
    assert not any(r.node_id in got["node"] for r in results[:20])  # tool-sourced: graph-hidden
    updated = tool(op="update", node_id=group.node_id, title="Early exploration")
    assert updated["ok"] and updated["node"]["title_pinned"] is True
    refused = tool(op="supersede", node_id=group.node_id, title="x")
    assert refused["ok"] is False and refused["error"] == "invalid_request"


def _era_ledger(db: StateDB, session_id: str = "s1", asks: int = 25) -> list[int]:
    """``asks`` goal roots, one per user message; asks after the 4th are titled SECRETASK."""
    message_ids = []
    for turn in range(1, asks + 1):
        mid = add_message(db, session_id, role="user", turn_id=turn, text=f"ask {turn}")
        message_ids.append(mid)
        db.add_ledger_node(
            session_id,
            _req(
                f"SECRETASK {turn}" if turn > 4 else f"ask {turn}",
                source_kind="user",
                source_ref=f"message:{mid}",
                anchor_turn_id=turn,
                anchor_message_id=mid,
            ),
        )
    db.apply_ledger_folds(session_id, plan_ledger_folds)
    return message_ids


@_needs_fold_store
def test_fork_copy_recomputes_a_group_cut_mid_way(db: StateDB) -> None:
    add_session(db, "fork4")
    message_ids = _era_ledger(db)
    src = db.get_ledger_view("s1")
    first_era = min((n for n in src.nodes if n.kind == "group"), key=lambda n: n.seq)
    assert "SECRETASK 6" in first_era.title  # the source group spans the cut
    with db._session() as session:
        db._copy_ledger_prefix_in_conn(
            session, src_session_id="s1", dst_session_id="fork4", max_message_id=message_ids[2]
        )
    view = db.get_ledger_view("fork4")
    (group,) = [n for n in view.nodes if n.kind == "group"]
    members = fold_members(view, group.node_id)
    assert [m.title for m in members] == ["ask 1", "ask 2", "ask 3"]
    assert group.title.startswith("3 earlier asks: ask 1")
    assert "SECRETASK" not in group.title and "SECRETASK" not in group.detail
    fork_ids = {n.node_id for n in view.nodes}
    assert all(line.split(" ", 1)[0] in fork_ids for line in group.detail.splitlines())
    assert "SECRETASK" not in render_ledger(view, char_budget=4000)


@_needs_fold_store
def test_fork_copy_of_a_cut_pinned_group_keeps_the_title_and_recomputes_the_detail(db: StateDB) -> None:
    add_session(db, "fork5")
    message_ids = _era_ledger(db)
    first_era = min((n for n in db.get_ledger_view("s1").nodes if n.kind == "group"), key=lambda n: n.seq)
    db.update_ledger_node("s1", first_era.node_id, title="Opening asks")
    with db._session() as session:
        db._copy_ledger_prefix_in_conn(
            session, src_session_id="s1", dst_session_id="fork5", max_message_id=message_ids[2]
        )
    (group,) = [n for n in db.get_ledger_view("fork5").nodes if n.kind == "group"]
    assert group.title == "Opening asks" and group.title_pinned
    assert "SECRETASK" not in group.detail and len(group.detail.splitlines()) == 3


@_needs_fold_store
def test_share_snapshot_recomputes_a_group_cut_mid_way(db: StateDB) -> None:
    message_ids = _era_ledger(db)
    snap = ledger_share_snapshot(db.get_ledger_view("s1"), message_watermark=message_ids[2])
    (group,) = [n for n in snap.nodes if n.kind == "group"]
    assert group.title.startswith("3 earlier asks: ask 1")
    assert all("SECRETASK" not in n.title and "SECRETASK" not in n.detail for n in snap.nodes)
    kept = {n.node_id for n in snap.nodes}
    assert all(line.split(" ", 1)[0] in kept for line in group.detail.splitlines())
    # An uncut snapshot keeps the stored summaries verbatim.
    full = ledger_share_snapshot(db.get_ledger_view("s1"), message_watermark=None)
    stored = {n.node_id: n for n in db.get_ledger_view("s1").nodes}
    assert all(n.title == stored[n.node_id].title for n in full.nodes)


def _random_store_ledger(db: StateDB, session_id: str, seed: int) -> list[str]:
    """Interleave random writes with fold passes; return the invariant violations found."""
    rnd = random.Random(seed)
    goals: list[Any] = []
    turn = 0
    previous: dict[str, Any] = {}
    problems: list[str] = []
    for step in range(rnd.randint(120, 260)):
        roll = rnd.random()
        if roll < 0.1 or not goals:
            turn += 1
            mid = add_message(db, session_id, role="user", turn_id=turn, text=f"ask {turn}")
            goals.append(
                db.add_ledger_node(
                    session_id,
                    _req(
                        f"ask {turn}",
                        source_kind="user",
                        source_ref=f"message:{mid}",
                        anchor_turn_id=turn,
                        anchor_message_id=mid,
                    ),
                )
            )
        elif roll < 0.8:
            goal = goals[-1] if rnd.random() < 0.8 else rnd.choice(goals)
            name = rnd.choice(["bash", "read_file", "run_python"])
            outcome = "failed" if rnd.random() < 0.2 else "succeeded"
            db.add_ledger_node(
                session_id,
                _req(
                    f"{name} {outcome}",
                    kind="result",
                    parent_id=goal.node_id,
                    source_kind="tool",
                    source_ref=f"tool_audit:{step}",
                    anchor_turn_id=goal.anchor.turn_id,
                    anchor_message_id=goal.anchor.message_id,
                ),
            )
        elif roll < 0.9:
            goal = rnd.choice(goals)
            db.add_ledger_node(
                session_id,
                _req(
                    f"note {step}",
                    kind=rnd.choice(["fact", "decision", "question"]),
                    parent_id=goal.node_id,
                    anchor_turn_id=goal.anchor.turn_id,
                    anchor_message_id=goal.anchor.message_id,
                ),
            )
        else:
            groups = [n for n in db.get_ledger_view(session_id, limit=100000).nodes if n.kind == "group"]
            if groups:
                db.update_ledger_node(session_id, rnd.choice(groups).node_id, title=f"pinned {step}")
        if rnd.random() >= 0.3:
            continue
        db.apply_ledger_folds(session_id, plan_ledger_folds)
        if db.apply_ledger_folds(session_id, plan_ledger_folds) != 0:
            problems.append(f"seed {seed} step {step}: second fold pass changed the ledger")
        view = db.get_ledger_view(session_id, limit=100000)
        current = {n.node_id: n for n in view.nodes}
        for node_id, old in previous.items():
            new = current.get(node_id)
            if new is None:
                problems.append(f"seed {seed} step {step}: {node_id} deleted")
            elif new.parent_id != old.parent_id:
                problems.append(f"seed {seed} step {step}: {node_id} reparented")
            elif old.folded_into and new.folded_into != old.folded_into:
                problems.append(f"seed {seed} step {step}: {node_id} unfolded or moved")
        for node in current.values():
            if node.kind != "group":
                continue
            members = fold_members(view, node.node_id)
            if node.folded_into is not None:
                problems.append(f"seed {seed} step {step}: group {node.node_id} is a member")
            if not members:
                problems.append(f"seed {seed} step {step}: group {node.node_id} is empty")
            if [m.seq for m in members] != sorted(m.seq for m in members):
                problems.append(f"seed {seed} step {step}: group {node.node_id} members out of order")
        previous = current
    return problems


@_needs_fold_store
@pytest.mark.parametrize("seed", [0, 1, 2, 16, 23, 29])
def test_store_fold_passes_settle_and_never_delete_or_reparent(db: StateDB, seed: int) -> None:
    """Property test on the store: a fold pass right after another is a no-op (the planner reaches
    its leaf/era fixed point in one plan). Seeds 16, 23 and 29 hit an era fold that newly trips the
    leaf trigger; they fail with a single leaf-then-era round (``_FOLD_MAX_ROUNDS = 1``)."""
    assert _random_store_ledger(db, "s1", seed) == []
