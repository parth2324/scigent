"""The automatic session-ledger writer (LEDGER_V2_PLAN.md section 4.1).

Pins ``kernel.session_ledger.record_session_ledger`` after ledger v2: no source mapping at all (no
goal, tool or delegation nodes; the reply envelope drives the graph), the ``ingress`` and
``tool_batch`` stages are no-ops, and the turn-end workspace file scan writes ``artifact`` nodes
under the open contract (else roots) followed by the fold pass. Store behavior is pinned in
``tests/state/test_session_ledger.py``; the planner in ``tests/state/test_ledger_fold.py``.
"""

from __future__ import annotations

import itertools
import os
import threading
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from state.test_ledger_fold import apply_plan

from scigent.kernel import session_ledger as SLK
from scigent.state.session_ledger import (
    MAX_LEDGER_SOURCE_REF_CHARS,
    LedgerAnchor,
    LedgerFoldPlan,
    LedgerNode,
    LedgerNodeCreate,
    SessionLedgerView,
)
from scigent.workspace import changes

SID = "abcd1234"
TS = "2026-12-22T00:00:00+00:00"


class FakeLedgerDB:
    """Just the StateDB surface the recorder touches; ``add_ledger_node`` is idempotent by ref."""

    def __init__(self, sources: list[dict[str, Any]], *, existing: tuple[LedgerNode, ...] = ()) -> None:
        self.sources = sources
        self.nodes: list[LedgerNode] = list(existing)
        self.fail_refs: set[str] = set()
        self.fold_calls = 0
        self.fold_error: Exception | None = None
        self.source_reads = 0
        self.open_contract: LedgerNode | None = None
        self.unit_state_error: Exception | None = None
        self.turn_anchor: tuple[int | None, int | None] = (12, 40)
        self.anchor_error: Exception | None = None
        self._seq = itertools.count(len(self.nodes) + 1)

    def load_session_ledger_sources(self, session_id: str, *, limit: int) -> list[dict[str, Any]]:
        self.source_reads += 1
        recorded = {n.source_ref for n in self.nodes}
        return [s for s in self.sources if s["source_ref"] not in recorded][:limit]

    def get_ledger_unit_state(self, session_id: str) -> Any:
        assert session_id == SID
        if self.unit_state_error is not None:
            raise self.unit_state_error
        return SimpleNamespace(open_contract=self.open_contract)

    def latest_ledger_anchor(self, session_id: str) -> LedgerAnchor:
        if self.anchor_error is not None:
            raise self.anchor_error
        turn, mid = self.turn_anchor
        return LedgerAnchor(session_id=session_id, turn_id=turn, message_id=mid)

    def get_ledger_view(self, session_id: str, **_: Any) -> SessionLedgerView:
        return SessionLedgerView(session_id=session_id, revision=len(self.nodes), nodes=tuple(self.nodes))

    def ledger_existing_source_refs(self, session_id: str, source_kind: str, refs: Sequence[str]) -> set[str]:
        have = {n.source_ref for n in self.nodes if n.source_kind == source_kind}
        return {ref for ref in refs if ref in have}

    def apply_ledger_folds(self, session_id: str, planner: Callable[[Sequence[LedgerNode]], LedgerFoldPlan]) -> int:
        self.fold_calls += 1
        if self.fold_error is not None:
            raise self.fold_error
        plan = planner(list(self.nodes))
        if plan.empty:
            return 0
        self.nodes = apply_plan(self.nodes, plan, self._seq)
        return len(self.nodes)

    def add_ledger_node(self, session_id: str, req: LedgerNodeCreate) -> LedgerNode:
        if req.source_ref in self.fail_refs:
            raise RuntimeError("boom")
        for node in self.nodes:
            if req.source_ref is not None and node.source_ref == req.source_ref:
                return node
        seq = next(self._seq)
        node = LedgerNode(
            node_id=f"{seq:010x}",
            parent_id=req.parent_id,
            kind=req.kind,
            status=req.status,
            title=req.title,
            detail=req.detail,
            source_kind=req.source_kind,
            source_ref=req.source_ref,
            anchor=LedgerAnchor(
                session_id=session_id,
                turn_id=req.anchor_turn_id,
                message_id=req.anchor_message_id,
                message_uuid=req.anchor_message_uuid,
            ),
            created_at=TS,
            updated_at=TS,
            seq=seq,
        )
        self.nodes.append(node)
        return node


def _user(mid: int, turn: int, text: str) -> dict[str, Any]:
    ref = f"message:{mid}"
    return {
        "source_kind": "message",
        "source_ref": ref,
        "source_id": ref,
        "recorded_at": TS,
        "turn_id": turn,
        "message_id": mid,
        "role": "user",
        "text": text,
    }


def _tool(aid: int, turn: int | None, name: str, ok: bool) -> dict[str, Any]:
    ref = f"tool_audit:{aid}"
    return {
        "source_kind": "tool_audit",
        "source_ref": ref,
        "source_id": ref,
        "recorded_at": TS,
        "turn_id": turn,
        "tool_name": name,
        "effective_ok": ok,
    }


@pytest.fixture(autouse=True)
def _reset_counts() -> Iterator[None]:
    SLK._reset_session_ledger_recorder_failure_counts_for_tests()
    SLK._change_log.stop()
    yield
    SLK._change_log.stop()


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setattr(SLK, "_workspace_root", lambda session_id: root)
    return root


def _touch(root: Path, rel: str, *, through_workspace: bool = True) -> None:
    """Create a file; by default as a workspace write would (published on the change feed)."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    if through_workspace:
        changes.written(str(path))


# ---------------------------------------------------------------- no source mapping (ledger v2)


def _contract_node(node_id: str = "00000000c1", *, turn: int = 3, mid: int = 7) -> LedgerNode:
    return LedgerNode(
        node_id=node_id,
        parent_id=None,
        kind="note",  # stand-in for the B1 ``contract`` kind: the recorder reads only id + anchor
        status="active",
        title="Build the parser",
        detail="",
        source_kind="turn",
        source_ref=f"env:m{mid}:0:contract",
        anchor=LedgerAnchor(session_id=SID, turn_id=turn, message_id=mid, message_uuid=None),
        created_at=TS,
        updated_at=TS,
        seq=1,
    )


def _all_sources() -> list[dict[str, Any]]:
    return [
        _user(1, 1, "first ask"),
        _tool(10, 1, "Bash", True),
        {
            "source_kind": "delegation",
            "source_ref": "delegation:5",
            "recorded_at": TS,
            "turn_id": 1,
            "meta": {"tool_name": "delegate_task", "ok": True, "children": [{"child_session_id": "c0ffee01"}]},
        },
        {
            "source_kind": "stored_read",
            "source_ref": "stored_read:6",
            "recorded_at": TS,
            "turn_id": 1,
            "meta": {"tool_name": "read_table", "selector_id": "sel1", "row_count": 1},
        },
    ]


@pytest.mark.parametrize("stage", ["ingress", "tool_batch"])
def test_ingress_and_tool_batch_are_no_ops(stage: str, workspace: Path) -> None:
    _touch(workspace, "a.png")
    db = FakeLedgerDB(_all_sources())
    SLK.record_session_ledger(db, SID, stage=stage)
    assert db.nodes == [] and db.source_reads == 0 and db.fold_calls == 0


def test_turn_end_writes_no_goal_tool_or_delegation_nodes(workspace: Path) -> None:
    db = FakeLedgerDB(_all_sources())
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert db.nodes == [] and db.source_reads == 0
    assert not hasattr(SLK, "build_automatic_nodes")


def test_no_memo_derived_mapping_remains() -> None:
    assert not hasattr(SLK, "ledger_title") or SLK.ledger_title.__module__ == "scigent.state.session_ledger"
    source = Path(SLK.__file__).read_text(encoding="utf-8")
    assert "research_memo" not in source and '"memo"' not in source


def test_rerun_is_idempotent(workspace: Path) -> None:
    _touch(workspace, "a.png")
    db = FakeLedgerDB([])
    SLK.record_session_ledger(db, SID, stage="turn_end")
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert [n.source_ref for n in db.nodes] == ["file:a.png"]


def test_failures_are_counted_and_never_raise(workspace: Path) -> None:
    _touch(workspace, "a.png")
    _touch(workspace, "b.png")
    db = FakeLedgerDB([])
    db.fail_refs.add("file:a.png")
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert [n.source_ref for n in db.nodes] == ["file:b.png"]
    assert SLK.session_ledger_recorder_failure_counts() == {"node_insert": 1}


# ---------------------------------------------------------------- workspace file scan (4.2)


def test_scan_is_sorted_filtered_and_skips_hidden_cache_and_symlinks(tmp_path: Path) -> None:
    for rel in [
        "figures/b.png",
        "figures/a.SVG",
        "data/table.csv",
        "notes.md",
        "code/script.py",  # not an artifact extension
        ".hidden/x.png",
        "figures/.tmp.png",
        "__pycache__/m.json",
        "deep/er/report.pdf",
    ]:
        _touch(tmp_path, rel)
    try:
        os.symlink(tmp_path / "figures", tmp_path / "linked")
        os.symlink(tmp_path / "notes.md", tmp_path / "alias.md")
    except (OSError, NotImplementedError):
        pass  # no symlink privilege on this host: the remaining assertions still hold
    assert SLK.scan_workspace_artifacts(tmp_path) == [
        "data/table.csv",
        "deep/er/report.pdf",
        "figures/a.SVG",
        "figures/b.png",
        "notes.md",
    ]
    assert SLK.scan_workspace_artifacts(tmp_path / "missing") == []


def test_scan_drops_refs_over_the_limit_and_stops_at_the_entry_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_name = "a" * (MAX_LEDGER_SOURCE_REF_CHARS - len("file:") - len(".png") + 1) + ".png"
    _touch(tmp_path, long_name)
    _touch(tmp_path, "ok.png")
    assert SLK.scan_workspace_artifacts(tmp_path) == ["ok.png"]
    for i in range(10):
        _touch(tmp_path, f"many/{i:02d}.csv")
    monkeypatch.setattr(SLK, "FILE_SCAN_MAX_ENTRIES", 5)
    # Entries are visited in sorted order: the root's 3 entries ('aaa…png', 'many', 'ok.png'), then
    # 2 of many/; the cap is deterministic.
    assert SLK.scan_workspace_artifacts(tmp_path) == ["many/00.csv", "many/01.csv", "ok.png"]


def test_turn_end_records_new_files_under_the_open_contract(workspace: Path) -> None:
    _touch(workspace, "figures/umap.png")
    _touch(workspace, "data/de.csv")
    _touch(workspace, "code/run.py")
    db = FakeLedgerDB([])
    contract = _contract_node()
    db.open_contract = contract
    SLK.record_session_ledger(db, SID, stage="turn_end")
    files = db.nodes
    assert [(n.kind, n.source_kind, n.source_ref) for n in files] == [
        ("artifact", "file", "file:data/de.csv"),
        ("artifact", "file", "file:figures/umap.png"),
    ]
    png = files[1]
    assert png.title == "figures/umap.png" and png.detail.splitlines()[0] == "figures/umap.png"
    # Parented under the (old) contract, but anchored to the CURRENT turn (12, 40), not the
    # contract's (3, 7): a fork cut between the two must not list a file that did not exist yet.
    assert png.parent_id == contract.node_id and (png.anchor.turn_id, png.anchor.message_id) == (12, 40)
    # First appearance only: a rescan writes nothing new; a new file is picked up next turn.
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert len(db.nodes) == 2
    _touch(workspace, "figures/umap_v2.png")
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert db.nodes[-1].source_ref == "file:figures/umap_v2.png"


def test_turn_end_files_are_roots_without_an_open_contract(workspace: Path) -> None:
    _touch(workspace, "a.png")
    db = FakeLedgerDB([])
    SLK.record_session_ledger(db, SID, stage="turn_end")
    [node] = db.nodes
    # A quick-answer turn with no contract still anchors its artifact to the turn (forks copy it).
    assert node.parent_id is None and (node.anchor.turn_id, node.anchor.message_id) == (12, 40)


def test_anchor_read_failure_is_counted_and_files_are_still_written(workspace: Path) -> None:
    _touch(workspace, "a.png")
    db = FakeLedgerDB([])
    db.anchor_error = RuntimeError("store down")
    SLK.record_session_ledger(db, SID, stage="turn_end")
    [node] = db.nodes
    assert (node.anchor.turn_id, node.anchor.message_id) == (None, None)
    assert SLK.session_ledger_recorder_failure_counts() == {"anchor_read": 1}


def test_unit_state_failure_is_counted_and_files_become_roots(workspace: Path) -> None:
    _touch(workspace, "a.png")
    db = FakeLedgerDB([])
    db.unit_state_error = RuntimeError("store down")
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert [n.parent_id for n in db.nodes] == [None]
    assert SLK.session_ledger_recorder_failure_counts() == {"unit_state_read": 1}


def test_scan_skips_named_top_level_dirs_and_their_entry_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _touch(tmp_path, "aaaachild/figures/child.png")
    _touch(tmp_path, "nested/aaaachild/deep.png")  # only TOP-level names are skipped
    _touch(tmp_path, "zz_own.png")
    assert SLK.scan_workspace_artifacts(tmp_path, skip_top_dirs={"aaaachild"}) == [
        "nested/aaaachild/deep.png",
        "zz_own.png",
    ]
    # A big child tree never eats the parent's entry budget.
    for i in range(10):
        _touch(tmp_path, f"aaaachild/bulk/{i:02d}.csv")
    monkeypatch.setattr(SLK, "FILE_SCAN_MAX_ENTRIES", 6)
    assert "zz_own.png" in SLK.scan_workspace_artifacts(tmp_path, skip_top_dirs={"aaaachild"})


def test_turn_end_scan_leaves_child_session_dirs_to_the_child(workspace: Path) -> None:
    _touch(workspace, "child0001/figures/child.png")  # a delegate's nested artifact dir
    _touch(workspace, "figures/own.png")
    db = FakeLedgerDB([])
    db.list_child_sessions = lambda session_id: [{"id": "child0001"}]  # type: ignore[attr-defined]
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert [n.source_ref for n in db.nodes if n.source_kind == "file"] == ["file:figures/own.png"]


def test_file_scan_caps_new_files_per_turn_in_sorted_order(workspace: Path) -> None:
    for i in range(SLK.FILE_SCAN_MAX_NEW + 5):
        _touch(workspace, f"out/{i:03d}.json")
    db = FakeLedgerDB([])
    SLK.record_session_ledger(db, SID, stage="turn_end")
    files = [n for n in db.nodes if n.source_kind == "file"]  # (32 roots also trigger an era fold)
    assert len(files) == SLK.FILE_SCAN_MAX_NEW and files[0].source_ref == "file:out/000.json"
    assert all(n.parent_id is None and n.anchor.message_id == 40 for n in files)  # no contract: roots
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert sum(n.source_kind == "file" for n in db.nodes) == SLK.FILE_SCAN_MAX_NEW + 5


def test_file_scan_failure_is_counted_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(session_id: str) -> Path:
        raise RuntimeError("no config")

    monkeypatch.setattr(SLK, "_workspace_root", boom)
    db = FakeLedgerDB([])
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert db.nodes == [] and db.fold_calls == 0
    assert SLK.session_ledger_recorder_failure_counts() == {"file_scan": 1}


# ---------------------------------------------------------------- fold pass


def test_fold_runs_after_writes_only(workspace: Path) -> None:
    _touch(workspace, "a.png")
    db = FakeLedgerDB([])
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert db.fold_calls == 1
    SLK.record_session_ledger(db, SID, stage="turn_end")  # nothing new: no fold pass
    assert db.fold_calls == 1


def test_fold_failure_is_counted_and_never_raises(workspace: Path) -> None:
    _touch(workspace, "a.png")
    db = FakeLedgerDB([])
    db.fold_error = RuntimeError("lock timeout")
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert len(db.nodes) == 1
    assert SLK.session_ledger_recorder_failure_counts() == {"fold": 1}


def test_turn_end_artifacts_follow_the_fork_cut_on_the_real_store(workspace: Path) -> None:
    """An artifact anchors to the turn that produced it, so a fork cut before that turn never lists
    it even under an older open contract, and a fork cut after the turn carries it."""
    from state.ledger_support import add_message, add_session, make_sqlite_state_db

    from scigent.state.session_ledger import LedgerContractDraft, LedgerUnitPlan

    db = make_sqlite_state_db()
    try:
        for sid in ("src", "f_early", "f_late"):
            add_session(db, sid)
        m1 = add_message(db, "src", role="user", turn_id=1, text="build the parser")
        db.apply_ledger_unit_plan(
            "src",
            LedgerUnitPlan(
                base_ref=f"m{m1}:0",
                anchor_turn_id=1,
                anchor_message_id=m1,
                open_contract=LedgerContractDraft(title="Build the parser", criteria=("parses a",)),
            ),
        )
        m2 = add_message(db, "src", role="user", turn_id=2, text="go on")
        _touch(workspace, "figures/late.png")
        SLK.record_session_ledger(db, "src", stage="turn_end")
        (art,) = [n for n in db.get_ledger_view("src").nodes if n.kind == "artifact"]
        assert (art.anchor.turn_id, art.anchor.message_id) == (2, m2)
        with db._session() as session:
            db._copy_ledger_prefix_in_conn(session, src_session_id="src", dst_session_id="f_early", max_message_id=m1)
            db._copy_ledger_prefix_in_conn(session, src_session_id="src", dst_session_id="f_late", max_message_id=m2)
        assert not any(n.kind == "artifact" for n in db.get_ledger_view("f_early").nodes)
        assert any(n.node_id == art.node_id for n in db.get_ledger_view("f_late").nodes)
    finally:
        db._engine.dispose()  # type: ignore[attr-defined]


# --------------------------------------------------------------------------------------------
# The change feed replaces the walk after a session's first record
# --------------------------------------------------------------------------------------------


def test_after_the_first_walk_written_files_come_from_the_change_feed(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = FakeLedgerDB([])
    _touch(workspace, "a.png", through_workspace=False)
    SLK.record_session_ledger(db, SID, stage="turn_end")  # first record in this process: a walk
    assert [n.source_ref for n in db.nodes] == ["file:a.png"]
    walks: list[Path] = []
    real_scan = SLK.scan_workspace_artifacts
    monkeypatch.setattr(SLK, "scan_workspace_artifacts", lambda root, **kw: walks.append(root) or real_scan(root, **kw))
    _touch(workspace, "figures/b.png")
    _touch(workspace, ".hidden/c.png")  # the walk's filters apply to fed paths too
    _touch(workspace, "notes.txt")
    changes.written(str(workspace.parent / "elsewhere.png"))  # outside the workspace: ignored
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert walks == [] and [n.source_ref for n in db.nodes] == ["file:a.png", "file:figures/b.png"]
    _touch(workspace, "d.png", through_workspace=False)  # an unannounced write is not seen...
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert walks == [] and len(db.nodes) == 2


@pytest.mark.parametrize("scope", [None, "inside", "ancestor"])
def test_an_external_op_over_the_workspace_falls_back_to_the_walk(workspace: Path, scope: str | None) -> None:
    db = FakeLedgerDB([])
    SLK.record_session_ledger(db, SID, stage="turn_end")
    _touch(workspace, "sub/d.png", through_workspace=False)
    hint = {None: None, "inside": str(workspace / "sub"), "ancestor": str(workspace.parent)}[scope]
    changes.external(hint)
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert [n.source_ref for n in db.nodes] == ["file:sub/d.png"]


def test_an_external_op_elsewhere_does_not_walk(workspace: Path, tmp_path: Path) -> None:
    db = FakeLedgerDB([])
    SLK.record_session_ledger(db, SID, stage="turn_end")
    _touch(workspace, "d.png", through_workspace=False)
    other = tmp_path / "other"
    other.mkdir()
    changes.external(str(other))
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert db.nodes == []


def test_an_overflowed_change_log_falls_back_to_the_walk(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SLK._ChangeLog, "MAX_CHANGES", 2)
    monkeypatch.setattr(SLK, "_change_log", SLK._ChangeLog())
    db = FakeLedgerDB([])
    SLK.record_session_ledger(db, SID, stage="turn_end")
    _touch(workspace, "quiet.png", through_workspace=False)
    for i in range(3):
        _touch(workspace, f"f{i}.png")
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert [n.source_ref for n in db.nodes] == ["file:f0.png", "file:f1.png", "file:f2.png", "file:quiet.png"]
    SLK._change_log.stop()


def test_change_feed_from_another_thread_is_seen(workspace: Path) -> None:
    db = FakeLedgerDB([])
    SLK.record_session_ledger(db, SID, stage="turn_end")
    workers = [threading.Thread(target=_touch, args=(workspace, f"t{i}.png")) for i in range(8)]
    for t in workers:
        t.start()
    for t in workers:
        t.join()
    SLK.record_session_ledger(db, SID, stage="turn_end")
    assert sorted(n.source_ref for n in db.nodes) == [f"file:t{i}.png" for i in range(8)]
