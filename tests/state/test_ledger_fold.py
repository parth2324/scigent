"""Dynamic ledger granularity: the deterministic fold planner and the share snapshot.

Pins LEDGER_ONLY.md 3.2 and 4.3-4.5 on pure data (no store). ``apply_plan`` below mirrors the store
primitive's spec (4.4: upsert by source_ref, first member's anchor, pinned titles kept, only unfolded
non-superseded nodes join) so idempotency and monotonicity are checked end to end; the store itself
is pinned in ``test_session_ledger.py``.
"""

from __future__ import annotations

import itertools
import random
from collections.abc import Sequence

import pytest

from scigent.state.session_ledger import (
    FOLD_BRANCHING_MAX,
    FOLD_BUDGET_MAX,
    FOLD_ERA_SIZE,
    FOLD_KEEP_RECENT_LEAVES,
    FOLD_KEEP_RECENT_ROOTS,
    FOLD_MIN_NODES,
    FOLD_MIN_RUN,
    FOLD_ROOTS_MAX,
    LedgerAnchor,
    LedgerFoldPlan,
    LedgerNode,
    SessionLedgerView,
    fold_members,
    fold_stats,
    ledger_share_snapshot,
    ledger_title,
    plan_ledger_folds,
    top_level_nodes,
)

TS = "2026-12-22T00:00:00+00:00"


class Ledger:
    """A tiny in-memory ledger: ids and seqs are minted in insertion order."""

    def __init__(self) -> None:
        self.nodes: list[LedgerNode] = []
        self._seq = itertools.count(1)

    def add(
        self,
        title: str,
        *,
        kind: str = "note",
        parent: LedgerNode | str | None = None,
        status: str = "active",
        source_kind: str = "turn",
        message_id: int | None = None,
        detail: str = "",
    ) -> LedgerNode:
        seq = next(self._seq)
        node = LedgerNode(
            node_id=f"{seq:010x}",
            parent_id=parent.node_id if isinstance(parent, LedgerNode) else parent,
            kind=kind,  # type: ignore[arg-type]
            status=status,  # type: ignore[arg-type]
            title=title,
            detail=detail,
            source_kind=source_kind,  # type: ignore[arg-type]
            source_ref=f"src:{seq}",
            anchor=LedgerAnchor(session_id="s1", turn_id=seq, message_id=message_id if message_id is not None else seq),
            created_at=TS,
            updated_at=TS,
            seq=seq,
        )
        self.nodes.append(node)
        return node

    def tool(self, parent: LedgerNode, name: str = "run_python", ok: bool = True) -> LedgerNode:
        return self.add(f"{name} {'succeeded' if ok else 'failed'}", kind="result", parent=parent, source_kind="tool")

    def get(self, node_id: str) -> LedgerNode:
        return next(n for n in self.nodes if n.node_id == node_id)

    def set(self, node_id: str, **update: object) -> None:
        self.nodes = [n.model_copy(update=update) if n.node_id == node_id else n for n in self.nodes]

    def apply(self, plan: LedgerFoldPlan) -> None:
        self.nodes = apply_plan(self.nodes, plan, self._seq)

    def view(self) -> SessionLedgerView:
        return SessionLedgerView(
            session_id="s1",
            revision=len(self.nodes),
            nodes=tuple(self.nodes),
            total=len(self.nodes),
            active_total=sum(n.status == "active" for n in self.nodes),
        )


def apply_plan(nodes: Sequence[LedgerNode], plan: LedgerFoldPlan, seqs: itertools.count) -> list[LedgerNode]:  # type: ignore[type-arg]
    """The store primitive's semantics (LEDGER_ONLY.md 4.4) on a list."""
    out = list(nodes)
    for group in plan.groups:
        existing = next((n for n in out if n.kind == "group" and n.source_ref == group.source_ref), None)
        if existing is None:
            first = next(n for n in out if n.node_id == group.add_members[0])
            seq = next(seqs)
            existing = LedgerNode(
                node_id=f"{seq:010x}",
                parent_id=group.parent_id,
                kind="group",
                title=group.title,
                detail=group.detail,
                source_kind="fold",
                source_ref=group.source_ref,
                anchor=first.anchor,
                created_at=TS,
                updated_at=TS,
                seq=seq,
            )
            out.append(existing)
        elif not existing.title_pinned:
            out = [
                n.model_copy(update={"title": group.title, "detail": group.detail}) if n is existing else n for n in out
            ]
        gid = existing.node_id
        add = set(group.add_members)
        out = [
            n.model_copy(update={"folded_into": gid})
            if n.node_id in add and n.folded_into is None and n.status != "superseded"
            else n
            for n in out
        ]
    return out


def _one_goal_with_tools(count: int, *, status: str = "active") -> tuple[Ledger, LedgerNode]:
    led = Ledger()
    goal = led.add("Find the driver", kind="goal", status=status, source_kind="user")
    for i in range(count):
        led.tool(goal, name="run_python" if i % 3 else "read_file")
    return led, goal


# ---------------------------------------------------------------- structure helpers


def test_top_level_hides_members_and_their_subtrees_and_superseded() -> None:
    led = Ledger()
    goal = led.add("g", kind="goal")
    a = led.add("a", parent=goal, source_kind="tool")
    a_child = led.add("a child", parent=a)
    b = led.add("b", parent=goal, status="superseded")
    group = led.add("grp", kind="group", parent=goal, source_kind="fold")
    led.set(a.node_id, folded_into=group.node_id)
    top = top_level_nodes(led.view())
    assert [n.node_id for n in top] == [goal.node_id, group.node_id]
    assert a_child not in top and b not in top
    assert [m.node_id for m in fold_members(led.nodes, group.node_id)] == [a.node_id]


def test_ledger_title_is_first_line_collapsed_and_bounded() -> None:
    assert ledger_title("\n\n  spaced   out  \nnext") == "spaced out"
    assert len(ledger_title("x" * 500)) == 200
    assert ledger_title("   ") == ""


# ---------------------------------------------------------------- trigger thresholds


def test_leaf_trigger_needs_min_nodes() -> None:
    below, _ = _one_goal_with_tools(FOLD_MIN_NODES - 2)  # 23 visible
    at, _ = _one_goal_with_tools(FOLD_MIN_NODES - 1)  # 24 visible
    assert fold_stats(below.nodes).visible == FOLD_MIN_NODES - 1
    assert not fold_stats(below.nodes).fold_leaves and plan_ledger_folds(below.nodes).empty
    stats = fold_stats(at.nodes)
    assert stats.visible == FOLD_MIN_NODES and stats.branching > FOLD_BRANCHING_MAX and stats.fold_leaves


def _goals_with_leaves(goals: int, leaves: int, *, status: str = "resolved") -> Ledger:
    led = Ledger()
    for g in range(goals):
        goal = led.add(f"ask {g}", kind="goal", status=status, source_kind="user")
        for _ in range(leaves):
            led.tool(goal)
    return led


def test_leaf_trigger_on_budget_boundary() -> None:
    # Resolved goals are not ideas: budget = 24. Branching = leaves per goal (<= 6).
    at_budget = _goals_with_leaves(4, 5)  # visible 24 == budget, branching 5
    over_budget = _goals_with_leaves(5, 4)  # visible 25 > budget, branching 4
    s1, s2 = fold_stats(at_budget.nodes), fold_stats(over_budget.nodes)
    assert (s1.visible, s1.budget, s1.ideas, s1.branching) == (24, 24, 0, 5.0) and not s1.fold_leaves
    assert (s2.visible, s2.budget, s2.branching) == (25, 24, 4.0) and s2.fold_leaves
    # Active goals are ideas and raise the budget: the same shape no longer folds.
    s3 = fold_stats(_goals_with_leaves(5, 4, status="active").nodes)
    assert s3.ideas == 5 and s3.budget == 54 and not s3.fold_leaves


def test_leaf_trigger_on_branching_boundary() -> None:
    six = _goals_with_leaves(4, 6, status="active")  # visible 28 <= budget 48, branching 6.0
    seven = _goals_with_leaves(3, 7, status="active")  # visible 24, branching 7.0
    assert fold_stats(six.nodes).branching == FOLD_BRANCHING_MAX and not fold_stats(six.nodes).fold_leaves
    assert fold_stats(seven.nodes).branching == 7.0 and fold_stats(seven.nodes).fold_leaves


def test_budget_is_capped() -> None:
    led = Ledger()
    for i in range(30):
        led.add(f"q{i}", kind="question")
    assert fold_stats(led.nodes).budget == FOLD_BUDGET_MAX


def _roots_plus_notes(roots: int, notes: int) -> Ledger:
    led = Ledger()
    last = None
    for r in range(roots):
        last = led.add(f"ask {r}", kind="goal", status="resolved", source_kind="user")
    for i in range(notes):
        led.add(f"note {i}", parent=last)
    return led


def test_root_trigger_boundary() -> None:
    twelve = _roots_plus_notes(FOLD_ROOTS_MAX, FOLD_MIN_NODES - FOLD_ROOTS_MAX)
    thirteen = _roots_plus_notes(FOLD_ROOTS_MAX + 1, FOLD_MIN_NODES - FOLD_ROOTS_MAX - 1)
    small = _roots_plus_notes(FOLD_ROOTS_MAX + 1, 0)
    assert fold_stats(twelve.nodes).roots == 12 and not fold_stats(twelve.nodes).fold_roots
    assert fold_stats(thirteen.nodes).roots == 13 and fold_stats(thirteen.nodes).fold_roots
    assert not fold_stats(small.nodes).fold_roots  # under FOLD_MIN_NODES visible


# ---------------------------------------------------------------- leaf fold


def test_leaf_fold_keeps_the_newest_leaves_and_folds_the_rest_in_seq_order() -> None:
    led, goal = _one_goal_with_tools(23)
    plan = plan_ledger_folds(led.nodes)
    (group,) = plan.groups
    leaves = [n for n in led.nodes if n.parent_id == goal.node_id]
    assert group.source_ref == f"fold:leaf:{goal.node_id}" and group.parent_id == goal.node_id
    assert list(group.add_members) == [n.node_id for n in leaves[: 23 - FOLD_KEEP_RECENT_LEAVES]]
    led.apply(plan)
    top = top_level_nodes(led.nodes)
    kept = [n.node_id for n in top if n.kind == "result"]
    assert kept == [n.node_id for n in leaves[-FOLD_KEEP_RECENT_LEAVES:]]
    assert sum(n.kind == "group" for n in top) == 1


def test_leaf_titles_are_deterministic_counts_by_tool() -> None:
    led = Ledger()
    goal = led.add("Find the driver of the batch effect", kind="goal", source_kind="user")
    names = ["run_python"] * 8 + ["read_file"] * 5 + ["query_db"] * 4 + ["plot"] * 2 + ["fetch"] * 4
    for i, name in enumerate(names):
        led.tool(goal, name=name, ok=not (name == "run_python" and i < 2))
    led.add("delegate_task returned 1 child with failure", kind="result", parent=goal, source_kind="delegation")
    led.add("read_table stored read s1 returned 3 rows", kind="fact", parent=goal, source_kind="tool")
    led.tool(goal)  # three newest stay unfolded: delegation, stored read, this one
    (group,) = plan_ledger_folds(led.nodes).groups
    assert group.title == "23 tool steps: run_python ×8, read_file ×5, fetch ×4, +2 more (2 failed)"
    lines = group.detail.splitlines()
    assert lines[0] == f"Folded under {goal.node_id}: Find the driver of the batch effect"
    assert lines[1:6] == [
        "run_python: 8 (2 failed)",
        "read_file: 5 (0 failed)",
        "fetch: 4 (0 failed)",
        "query_db: 4 (0 failed)",
        "plot: 2 (0 failed)",
    ]
    assert lines[-1] == "seq 2-24"


def test_delegation_and_stored_read_names() -> None:
    led = Ledger()
    goal = led.add("g", kind="goal")
    for _ in range(21):
        led.add("delegate_task returned 2 children with failure", kind="result", parent=goal, source_kind="delegation")
    for _ in range(5):
        led.add("read_table stored read x returned 1 row", kind="fact", parent=goal, source_kind="tool")
    (group,) = plan_ledger_folds(led.nodes).groups
    assert group.title == "23 tool steps: delegation ×21, read_table ×2 (21 failed)"


def test_only_machine_leaves_fold() -> None:
    led, goal = _one_goal_with_tools(20)
    note = led.add("a decision", kind="decision", parent=goal)  # authored: never folds
    with_kid = led.tool(goal)
    led.add("follow-up", parent=with_kid)  # a leaf with children is not a leaf
    led.add("superseded", kind="result", parent=goal, source_kind="tool", status="superseded")
    for _ in range(3):
        led.tool(goal)
    (group,) = plan_ledger_folds(led.nodes).groups
    assert note.node_id not in group.add_members and with_kid.node_id not in group.add_members
    assert len(group.add_members) == 20


def test_new_group_needs_a_min_run_but_an_existing_group_extends_by_one() -> None:
    led = Ledger()
    hub = led.add("hub", kind="goal", status="resolved")
    for i in range(30):
        led.add(f"authored {i}", parent=hub)  # keeps the trigger on (branching) and never folds
    p = led.add("p", kind="goal", status="resolved")
    for _ in range(FOLD_KEEP_RECENT_LEAVES + FOLD_MIN_RUN - 1):
        led.tool(p)
    assert fold_stats(led.nodes).fold_leaves
    assert plan_ledger_folds(led.nodes).empty  # rest = 2 < FOLD_MIN_RUN
    led.tool(p)
    (group,) = plan_ledger_folds(led.nodes).groups
    assert len(group.add_members) == FOLD_MIN_RUN
    led.apply(plan_ledger_folds(led.nodes))
    assert plan_ledger_folds(led.nodes).empty
    newest = led.tool(p)  # one more: the oldest kept leaf now folds into the EXISTING group
    (ext,) = plan_ledger_folds(led.nodes).groups
    assert ext.source_ref == f"fold:leaf:{p.node_id}" and len(ext.add_members) == 1
    assert newest.node_id not in ext.add_members
    assert ext.title.startswith(f"{FOLD_MIN_RUN + 1} tool steps")
    led.apply(plan_ledger_folds(led.nodes))
    gid = next(n.node_id for n in led.nodes if n.kind == "group")
    members = fold_members(led.nodes, gid)
    assert [m.seq for m in members] == sorted(m.seq for m in members)
    assert len(members) == FOLD_MIN_RUN + 1


# ---------------------------------------------------------------- properties


def _big_session(seed: int) -> Ledger:
    rng = random.Random(seed)
    led = Ledger()
    goals: list[LedgerNode] = []
    for turn in range(40):
        goal = led.add(f"ask {turn}", kind="goal", status=rng.choice(["active", "resolved"]), source_kind="user")
        goals.append(goal)
        if rng.random() < 0.2:
            led.add(f"open q {turn}", kind="question", parent=goal)
        for _ in range(rng.randint(0, 12)):
            led.tool(goal, name=rng.choice(["run_python", "read_file", "query_db"]), ok=rng.random() > 0.2)
        if rng.random() < 0.3:
            led.add(f"decided {turn}", kind="decision", parent=goal)
    return led


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_plan_is_deterministic_and_order_insensitive(seed: int) -> None:
    led = _big_session(seed)
    plan = plan_ledger_folds(led.nodes)
    assert not plan.empty
    assert plan_ledger_folds(led.nodes) == plan
    shuffled = list(led.nodes)
    random.Random(seed).shuffle(shuffled)
    assert plan_ledger_folds(shuffled) == plan


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_apply_then_replan_is_empty_and_nothing_is_deleted_or_reparented(seed: int) -> None:
    led = _big_session(seed)
    before = {n.node_id: n for n in led.nodes}
    led.apply(plan_ledger_folds(led.nodes))
    assert plan_ledger_folds(led.nodes).empty
    after = {n.node_id: n for n in led.nodes}
    assert set(before) <= set(after)
    for node_id, node in before.items():
        assert after[node_id].parent_id == node.parent_id and after[node_id].status == node.status
    groups = [n for n in led.nodes if n.kind == "group"]
    assert groups and all(g.folded_into is None for g in groups)  # groups are never members
    stats = fold_stats(led.nodes)
    assert stats.visible < len(top_level_nodes(before.values()))


@pytest.mark.parametrize("seed", [1, 2])
def test_folding_is_monotone_across_growth(seed: int) -> None:
    led = _big_session(seed)
    rng = random.Random(seed + 100)
    folded: dict[str, str] = {}
    for _round in range(6):
        led.apply(plan_ledger_folds(led.nodes))
        assert plan_ledger_folds(led.nodes).empty
        current = {n.node_id: n.folded_into for n in led.nodes if n.folded_into}
        assert all(current.get(k) == v for k, v in folded.items())  # never unfolded, never moved
        folded = current
        goal = led.add(f"new ask {_round}", kind="goal", source_kind="user")
        for _ in range(rng.randint(3, 9)):
            led.tool(goal)


# ---------------------------------------------------------------- era fold


def test_era_fold_chunks_old_roots_and_keeps_recent_and_open_questions() -> None:
    led = _roots_plus_notes(20, 4)
    roots = [n for n in led.nodes if n.kind == "goal"]
    led.add("still open?", kind="question", parent=roots[2])  # keeps root 2 live
    # 25 visible > 24 budget would also leaf-fold, but notes are authored: no leaf group.
    plan = plan_ledger_folds(led.nodes)
    assert [g.source_ref for g in plan.groups] == [f"fold:era:{roots[0].node_id}", f"fold:era:{roots[7].node_id}"]
    first, second = plan.groups
    assert first.parent_id is None and len(first.add_members) == FOLD_ERA_SIZE
    assert list(first.add_members) == [r.node_id for r in [roots[0], roots[1], *roots[3:7]]]
    assert list(second.add_members) == [r.node_id for r in roots[7:13]]
    assert first.title == "6 earlier asks: ask 0 … ask 6"
    assert first.detail.splitlines()[0] == f"{roots[0].node_id} ask 0"
    led.apply(plan)
    top_roots = [n for n in top_level_nodes(led.nodes) if n.parent_id is None and n.kind != "group"]
    # root 2 (open question), 13 (partial chunk waits) and the newest FOLD_KEEP_RECENT_ROOTS stay.
    assert [n.title for n in top_roots] == ["ask 2", "ask 13"] + [f"ask {i}" for i in range(14, 20)]
    assert len(top_roots) == 2 + FOLD_KEEP_RECENT_ROOTS
    assert plan_ledger_folds(led.nodes).empty  # era groups are never extended; a partial chunk waits


def test_era_fold_hides_the_whole_subtree_of_a_folded_root() -> None:
    led = _roots_plus_notes(20, 4)
    first = led.nodes[0]
    child = led.add("under the first ask", kind="decision", parent=first)
    led.apply(plan_ledger_folds(led.nodes))
    assert child not in top_level_nodes(led.nodes)


# ---------------------------------------------------------------- retitle and pinning


def test_stale_title_is_retitled_and_a_pinned_title_is_left_alone() -> None:
    led, goal = _one_goal_with_tools(23)
    led.apply(plan_ledger_folds(led.nodes))
    group = next(n for n in led.nodes if n.kind == "group")
    led.set(group.node_id, title="stale")
    (retitle,) = plan_ledger_folds(led.nodes).groups
    assert retitle.add_members == () and retitle.title.startswith("20 tool steps")
    led.set(group.node_id, title_pinned=True)
    assert plan_ledger_folds(led.nodes).empty  # pinned: no title/detail-only entries
    led.set(goal.node_id, title="Find the true driver")  # changes the deterministic detail
    assert plan_ledger_folds(led.nodes).empty


def test_pinned_group_still_gains_members_and_keeps_its_title() -> None:
    led = Ledger()
    hub = led.add("hub", kind="goal", status="resolved")
    for i in range(30):
        led.add(f"authored {i}", parent=hub)
    p = led.add("p", kind="goal", status="resolved")
    for _ in range(6):
        led.tool(p)
    led.apply(plan_ledger_folds(led.nodes))
    group = next(n for n in led.nodes if n.kind == "group")
    led.set(group.node_id, title="My name", title_pinned=True)
    led.tool(p)
    (ext,) = plan_ledger_folds(led.nodes).groups
    assert len(ext.add_members) == 1
    led.apply(plan_ledger_folds(led.nodes))
    assert led.get(group.node_id).title == "My name"
    assert len(fold_members(led.nodes, group.node_id)) == 4


# ---------------------------------------------------------------- share snapshot


def test_share_snapshot_cuts_at_the_watermark_with_ancestor_and_group_closure() -> None:
    led = Ledger()
    goal = led.add("late goal", kind="goal", message_id=50)  # after the cut, but an ancestor
    early = led.add("early", kind="fact", parent=goal, message_id=5)
    late = led.add("late", kind="fact", parent=goal, message_id=60)
    free = led.add("unanchored", kind="note")
    led.set(free.node_id, anchor=LedgerAnchor(session_id="s1"))
    group = led.add("grp", kind="group", source_kind="fold", parent=goal, message_id=40)
    led.set(early.node_id, folded_into=group.node_id)
    snap = ledger_share_snapshot(led.view(), message_watermark=10)
    ids = {n.node_id: n for n in snap.nodes}
    assert set(ids) == {goal.node_id, early.node_id, free.node_id, group.node_id}
    assert late.node_id not in ids
    assert ids[goal.node_id].anchor_message_id is None and ids[early.node_id].anchor_message_id == 5
    assert ids[early.node_id].folded_into == group.node_id
    assert [n.seq for n in snap.nodes] == sorted(n.seq for n in snap.nodes)
    dumped = snap.model_dump(mode="json")
    assert "source_kind" not in dumped["nodes"][0] and "source_ref" not in dumped["nodes"][0]
    assert snap.total == 4 and not snap.truncated and snap.session_id == "s1"
    everything = ledger_share_snapshot(led.view(), message_watermark=None)
    assert len(everything.nodes) == len(led.nodes)


# ---------------------------------------------------------------- ledger v2: units in the snapshot


def test_share_snapshot_carries_units_like_groups_and_drops_hidden_nodes() -> None:
    led = Ledger()
    contract = led.add("Build the parser", kind="contract", source_kind="envelope", message_id=5)
    version = led.add(
        "Acceptance criteria (v1)", kind="criteria", parent=contract, source_kind="envelope", message_id=5
    )
    crit = led.add("parses a", kind="criterion", parent=version, source_kind="envelope", message_id=5)
    verdict = led.add("met", kind="verdict", parent=crit, source_kind="check", message_id=5)
    late_result = led.add("done", kind="result", parent=contract, source_kind="envelope", message_id=20)
    tool = led.tool(contract)
    led.set(tool.node_id, anchor=LedgerAnchor(session_id="s1", message_id=5))
    root_artifact = led.add("plot.png", kind="artifact", source_kind="file", message_id=5)
    unit = led.add(
        "Build the parser",
        kind="unit",
        source_kind="fold",
        message_id=5,
        detail="Closed unit: 1 criteria, 1 results.",
    )
    led.set(contract.node_id, folded_into=unit.node_id, status="resolved")
    snap = ledger_share_snapshot(led.view(), message_watermark=10)
    ids = {n.node_id: n for n in snap.nodes}
    assert set(ids) == {contract.node_id, version.node_id, crit.node_id, unit.node_id}
    for hidden in (verdict, tool, root_artifact, late_result):
        assert hidden.node_id not in ids
    assert ids[contract.node_id].folded_into == unit.node_id
    # cut mid-way: the unit keeps its title, its detail is recounted over the kept nodes
    assert ids[unit.node_id].title == "Build the parser"
    assert ids[unit.node_id].detail == "Closed unit: 1 criteria, 0 results."
    everything = ledger_share_snapshot(led.view(), message_watermark=None)
    full = {n.node_id: n for n in everything.nodes}
    assert late_result.node_id in full and verdict.node_id not in full
    assert full[unit.node_id].detail == "Closed unit: 1 criteria, 1 results."


def test_share_snapshot_keeps_a_hidden_node_a_visible_one_hangs_under() -> None:
    led = Ledger()
    goal = led.add("goal", kind="goal")
    tool = led.tool(goal)
    child = led.add("note under a tool step", kind="note", parent=tool)
    snap = ledger_share_snapshot(led.view(), message_watermark=None)
    assert {n.node_id for n in snap.nodes} == {goal.node_id, tool.node_id, child.node_id}
